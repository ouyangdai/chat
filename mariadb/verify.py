"""Run Tinode against an isolated MariaDB 11.8 instance. Run from Tinode's module root."""
import base64
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess as sp
import tempfile
import time
from urllib.parse import quote

SRC = Path.cwd()
HERE = Path(__file__).resolve().parent
IMAGE = "mariadb@sha256:2b25eed044d8a905fc485627cd479a424b44561ae5f5a39b63cc3e89edbb20d8"


def check(ok, label):
    if not ok:
        raise RuntimeError(label)


def docker(*args, **kw):
    return sp.check_output(["docker", *args], text=True, **kw).strip()


def exercise(port, api_key, write):
    def request(path, packet=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            headers = {"X-Tinode-APIKey": api_key, "Content-Type": "application/json"}
            body = json.dumps(packet) if packet is not None else None
            conn.request("POST" if body else "GET", path, body=body, headers=headers)
            response = conn.getresponse()
            check(response.status in (200, 201), "HTTP %d" % response.status)
            return json.loads(response.read() or b"{}")
        finally:
            conn.close()

    endpoint = "/v0/channels/lp"
    session = request(endpoint)["ctrl"]
    check(session["code"] == 201, "session creation")
    channel = endpoint + "?sid=" + quote(session["params"]["sid"], safe="")

    def rpc(verb, seq, expected, **fields):
        request(channel, {verb: dict(fields, id=str(seq))})
        rows = []
        for _ in range(20):
            packet = request(channel)
            if "data" in packet:
                rows.append(packet["data"])
            ctrl = packet.get("ctrl", {})
            if ctrl.get("id") == str(seq):
                print(verb, ctrl["code"])
                check(ctrl["code"] == expected, verb)
                return ctrl, rows
        raise RuntimeError("No matching response for " + verb)

    rpc("hi", 1, 200, ver="0.25", ua="Tinode MariaDB check")
    if not write:
        return
    login = "probe" + secrets.token_hex(5) + ":" + secrets.token_hex(18)
    secret = base64.b64encode(login.encode()).decode()
    signup, _ = rpc("acc", 2, 201, user="new", scheme="basic", secret=secret, login=False)
    logged, _ = rpc("login", 3, 200, scheme="basic", secret=secret)
    check(logged["params"]["user"] == signup["params"]["user"], "new account login")
    sub, _ = rpc("sub", 4, 200, topic="new")
    topic = sub["topic"]
    check(topic.startswith("grp"), "group topic")
    content = "你好，MariaDB！🌱"
    pub, _ = rpc("pub", 5, 202, topic=topic, noecho=True, content=content)
    seq = pub["params"]["seq"]
    got, rows = rpc("get", 6, 208, topic=topic, what="data", data={"since": seq, "limit": 1})
    check(got["params"]["count"] == len(rows) == 1, "message count")
    check((rows[0]["seq"], rows[0]["topic"], rows[0]["content"]) == (seq, topic, content),
          "message round trip")
    print("Chinese text and emoji OK")


def check_database(tmp, addr, query, db, api_key, salt):
    write = db == "tinode_probe"
    check(db in ("tinode_probe", "tinode"), "invalid test database")
    check(not query(f"SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME='{db}';"),
          "database already exists")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    schema = db.replace("_", r"\_")
    init_user, app_user = db + "init", db + "app"
    init_pw, app_pw = secrets.token_hex(24), secrets.token_hex(24)
    for user, pw, extra in [(init_user, init_pw, ",CREATE,INDEX,REFERENCES"), (app_user, app_pw, "")]:
        query(f"CREATE USER '{user}'@'%' IDENTIFIED BY '{pw}'; "
              f"GRANT SELECT,INSERT,UPDATE,DELETE{extra} ON `{schema}`.* TO '{user}'@'%';")

    folder = tmp / ("config-" + db)
    folder.mkdir(mode=0o700)
    base = folder / "base.conf"
    base.write_text(json.dumps({
        "listen": f"127.0.0.1:{port}", "api_key_salt": salt, "push": [],
        "auth_config": {"basic": {}, "token": {"expire_in": 3600}}, "store_config": {}
    }))
    for user, pw, filename, flags in [(init_user, init_pw, "init.conf", []),
                                      (app_user, app_pw, "app.conf", ["--no_init"])]:
        command = [str(tmp / "prepare"), "-config", str(base), "-out", filename,
                   "-addr", addr, "-database", db, "-user", user]
        sp.run(command, cwd=folder, input=pw, text=True, check=True, timeout=10)
        check((folder / filename).stat().st_mode & 0o777 == 0o600, "file mode")
        sp.run([str(tmp / "init-db"), "--config=" + filename, *flags], cwd=folder,
               check=True, timeout=35)
        if user == init_user:
            query(f"DROP USER '{init_user}'@'%';")

    with (folder / "tinode.log").open("w") as log:
        child = sp.Popen([str(tmp / "tinode"), "--config=app.conf", "--static_data=-"],
                         cwd=folder, stdout=log, stderr=sp.STDOUT)
        try:
            for _ in range(100):
                check(child.poll() is None, "Tinode failed to start")
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                    break
                except OSError:
                    time.sleep(0.15)
            else:
                raise RuntimeError("Tinode timeout")
            active = query("SELECT COUNT(*) FROM information_schema.PROCESSLIST "
                           f"WHERE user='{app_user}' AND db='{db}';")
            check(int(active) > 0, "Tinode database connection")
            exercise(port, api_key, write)
            counts = query(f"""USE {db};
                SELECT COUNT(*) FROM information_schema.tables
                    WHERE table_schema=DATABASE() AND table_type='BASE TABLE';
                SELECT `value` FROM kvmeta WHERE `key`='version';
                SELECT COUNT(*),SUM(name='sys') FROM topics;
                SELECT (SELECT COUNT(*) FROM users),(SELECT COUNT(*) FROM auth),
                       (SELECT COUNT(*) FROM messages),(SELECT COUNT(*) FROM subscriptions),
                       (SELECT COUNT(*) FROM fileuploads);""").splitlines()
            print(db, counts)
            check(counts[:2] == ["13", "116"], "schema")
            if write:
                check(counts[3].startswith("1\t1\t1\t"), "test writes")
            else:
                check(counts[2:] == ["1\t1", "0\t0\t0\t0\t0"], "expected empty business tables")
        finally:
            child.terminate()
            try:
                child.wait(timeout=20)
            except sp.TimeoutExpired:
                child.kill()
                child.wait()


def run(tmp):
    check((SRC / "go.mod").read_text().startswith("module github.com/tinode/chat\n"),
          "run from the Tinode module root")
    check(not os.getenv("DOCKER_HOST") or os.environ["DOCKER_HOST"].startswith("unix://"),
          "use a local Docker daemon")
    endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    check(endpoint.startswith("unix://"), "use a local Docker context")
    cli = (SRC / "tn-cli/tn-cli.py").read_text()
    api_key = re.search(r"--api-key', default='([-_a-zA-Z0-9]+)'", cli).group(1)
    default = (SRC / "server/tinode.conf").read_text()
    salt = re.search(r'"api_key_salt":\s*"([^"]+)"', default).group(1)
    for binary, source in [("tinode", "./server"), ("init-db", "./tinode-db"),
                           ("prepare", str(HERE / "prepare.go")), ("mysql.test", "./server/db/mysql/tests")]:
        cmd = ["go", "test", "-c"] if binary == "mysql.test" else ["go", "build"]
        sp.run(cmd + ["-mod=readonly", "-tags", "mysql", "-o", str(tmp / binary), source], check=True)
    # Validate handling of the real commented configuration without using its database.
    candidate = tmp / "candidate.conf"
    command = [str(tmp / "prepare"), "-config", "server/tinode.conf", "-out", str(candidate),
               "-uploads", str(tmp / "new-uploads"), "-addr", "127.0.0.1:33308"]
    secret = secrets.token_hex(24)
    sp.run(command, input=secret, text=True, check=True)
    cfg = json.loads(candidate.read_text())
    store = cfg["store_config"]
    check(cfg["api_key_salt"] == salt and store["uid_key"] not in default and
          cfg["auth_config"]["token"]["key"] not in default, "key isolation")
    check(store["use_adapter"] == "mysql" and list(store["adapters"]) == ["mysql"] and
          store["adapters"]["mysql"]["Passwd"] == secret, "adapter configuration")
    check(candidate.stat().st_mode & 0o777 == 0o600, "candidate permissions")
    retry = sp.run(command, input=secrets.token_hex(24), text=True, capture_output=True)
    check(retry.returncode and cfg == json.loads(candidate.read_text()), "overwrite protection")
    print("Candidate configuration checks passed")
    pw = secrets.token_hex(24)
    cid = docker("run", "--rm", "--detach", "--tmpfs", "/var/lib/mysql:rw,size=512m",
                 "--publish", "127.0.0.1::3306", "--env", "MARIADB_ROOT_PASSWORD", IMAGE,
                 env=dict(os.environ, MARIADB_ROOT_PASSWORD=pw))
    check(re.fullmatch("[0-9a-f]{64}", cid), "container ID")

    def query(sql):
        return docker("exec", "-i", "--env", "MYSQL_PWD", cid, "mariadb", "--no-defaults",
                      "-uroot", "--batch", "-N", input=sql + "\n", env=dict(os.environ, MYSQL_PWD=pw))

    try:
        for _ in range(60):
            if sp.run(["docker", "exec", cid, "healthcheck.sh", "--connect", "--innodb_initialized"],
                      capture_output=True).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("MariaDB readiness timeout")
        addr = docker("port", cid, "3306/tcp")
        check(re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{3,4}", addr), "local Docker port")
        print(query("SELECT VERSION(), @@default_storage_engine;"))
        mysql = dict(User="root", Net="tcp", Addr=addr, DBName="tinode_test", Passwd=pw,
                     ParseTime=True, Collation="utf8mb4_0900_ai_ci")
        config = {"reset_db_data": False, "adapters": {"mysql": mysql}}
        (tmp / "test.conf").write_text(json.dumps(config))
        result = sp.run([str(tmp / "mysql.test"), "-test.v", "-test.timeout=120s"],
                        cwd=tmp, stdout=sp.PIPE, stderr=sp.STDOUT, text=True, timeout=135)
        if result.returncode:
            raise RuntimeError(result.stdout.replace(pw, "[redacted]")[-2000:])
        print("Database tests passed:", result.stdout.count("--- PASS:"))
        for db in ("tinode_probe", "tinode"):
            check_database(tmp, addr, query, db, api_key, salt)
    finally:
        docker("stop", "-t", "15", cid)
        print("Temporary MariaDB stopped")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="tinode-mariadb-") as directory:
        run(Path(directory).resolve())
