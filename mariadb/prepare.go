// Command prepare creates a separate Tinode configuration for a new MariaDB.
// Run it from the Tinode module. It never connects to a database or replaces a file.
package main

import (
	"bytes"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/tinode/jsonco"
)

type object = map[string]any

func randomKey(n int) string {
	buf := make([]byte, n)
	rand.Read(buf)
	return base64.StdEncoding.EncodeToString(buf)
}

func run() error {
	base := flag.String("config", "", "current Tinode configuration to read")
	out := flag.String("out", "", "new file to create (must not exist)")
	addr := flag.String("addr", "", "MariaDB endpoint at IPv4:port")
	bridge := flag.String("bridge", "", "optional private Docker bridge CIDR for a shared MariaDB instance")
	user := flag.String("user", "tinode", "dedicated database user")
	database := flag.String("database", "tinode", "new database name")
	uploads := flag.String("uploads", "", "separate absolute directory for new fs uploads")
	flag.Parse()
	if *base == "" || *out == "" || flag.NArg() != 0 {
		return errors.New("specify -config and -out, supply the new database password on stdin")
	}
	host, port, err := net.SplitHostPort(*addr)
	n, parseErr := strconv.Atoi(port)
	if err != nil || parseErr != nil || n < 1 || n > 65535 {
		return errors.New("expected an IPv4 address and port")
	}
	if *bridge == "" {
		if host != "127.0.0.1" {
			return errors.New("only loopback is allowed without -bridge")
		}
	} else {
		ip := net.ParseIP(host)
		_, subnet, e := net.ParseCIDR(*bridge)
		if e != nil || ip.To4() == nil || !ip.IsPrivate() || !subnet.Contains(ip) || !subnet.IP.IsPrivate() {
			return errors.New("expected a private IPv4 address in the specified bridge")
		}
		if ones, bits := subnet.Mask.Size(); bits != 32 || ones < 16 || ones > 30 {
			return errors.New("expected a private Docker bridge between /16 and /30")
		}
	}
	valid := regexp.MustCompile("^[a-zA-Z][a-zA-Z0-9_]{0,31}$")
	if !valid.MatchString(*user) || strings.EqualFold(*user, "root") || !valid.MatchString(*database) {
		return errors.New("expected a dedicated user and a simple database name")
	}
	switch strings.ToLower(*database) {
	case "mysql", "information_schema", "performance_schema", "sys":
		return errors.New("refusing a system database")
	}
	f, err := os.Open(*base)
	if err != nil {
		return err
	}
	defer f.Close()
	dec := json.NewDecoder(jsonco.New(f))
	dec.UseNumber()
	var config object
	if dec.Decode(&config) != nil || dec.Decode(new(any)) != io.EOF {
		return errors.New("invalid Tinode configuration")
	}
	store, _ := config["store_config"].(object)
	auth, _ := config["auth_config"].(object)
	token, _ := auth["token"].(object)
	if store == nil || token == nil {
		return errors.New("expected store_config and auth_config.token")
	}
	media, _ := config["media"].(object)
	if handler, _ := media["use_handler"].(string); handler == "fs" {
		handlers, _ := media["handlers"].(object)
		fs, _ := handlers["fs"].(object)
		old, _ := fs["upload_dir"].(string)
		if fs == nil || !filepath.IsAbs(*uploads) || filepath.Clean(*uploads) == "/" || filepath.Clean(*uploads) == filepath.Clean(old) {
			return errors.New("supply a separate absolute -uploads directory for the new service")
		}
		fs["upload_dir"] = filepath.Clean(*uploads)
	} else if handler != "" {
		return errors.New("review external media storage isolation before switching")
	}
	pass, err := io.ReadAll(io.LimitReader(os.Stdin, 1025))
	if err != nil || len(pass) > 1024 {
		return errors.New("failed to read password")
	}
	pass = bytes.TrimRight(pass, "\r\n")
	if len(pass) == 0 || bytes.ContainsAny(pass, "\r\n\x00") || !utf8.Valid(pass) {
		return errors.New("expected a non-empty, one-line UTF-8 database password on stdin")
	}
	oldAdapters, _ := store["adapters"].(object)
	oldMySQL, _ := oldAdapters["mysql"].(object)
	mysql := object{"User": *user, "Passwd": string(pass), "Net": "tcp", "Addr": *addr, "DBName": *database,
		"ParseTime": true, "Collation": "utf8mb4_0900_ai_ci"}
	for _, key := range []string{"max_open_conns", "max_idle_conns", "conn_max_lifetime", "sql_timeout"} {
		if v, ok := oldMySQL[key]; ok {
			mysql[key] = v
		}
	}
	if *bridge != "" {
		mysql["max_open_conns"] = 6
		mysql["max_idle_conns"] = 2
		mysql["conn_max_lifetime"] = 60
		mysql["sql_timeout"] = 10
	}
	store["use_adapter"] = "mysql"
	store["adapters"] = object{"mysql": mysql}
	store["uid_key"] = randomKey(16)
	token["key"] = randomKey(32)
	data, err := json.MarshalIndent(config, "", "  ")
	if err != nil {
		return errors.New("configuration could not be serialized")
	}
	dst, err := os.OpenFile(*out, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	_, err = dst.Write(append(data, '\n'))
	if closeErr := dst.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return fmt.Errorf("candidate file incomplete: %w", err)
	}
	return nil
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
