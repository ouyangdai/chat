# Tinode 的 MariaDB 空库配置与验证

本工具配合 Tinode 的 Go 工程使用。支持在现有 MariaDB 11.8 实例中为 Tinode 配置独立空库。

## 复用社交 CRM 的 MariaDB

Tinode 可以与其他应用共用一个 MariaDB 实例。为 Tinode 使用独立数据库和专用账号，通过宿主机的 Docker 私有网桥连接。

在现有配置的副本上运行 `prepare.go`。将 `-addr` 设为 MariaDB 容器的私有 IPv4 地址和端口，将 `-bridge` 设为该 Docker 网桥的 CIDR，并指定专用账号、库名和上传目录。网桥模式下，工具将连接池设为最多 6 个连接、最多 2 个空闲连接，连接最长复用 60 秒，SQL 请求超时为 10 秒。省略 `-bridge` 时只接受回环地址。

容器重建可能改变地址。让部署配置使用稳定的内部地址，或在启动和容器重建后重新检查当前地址。切换后核对 Tinode 的实际连接，再检查旧实例是否仍有依赖。

## 重跑本地验证

在 Tinode 工程根目录运行。需要 Go 1.26、Python 3.9+ 和本机 Docker。首次构建可能下载依赖和固定摘要的官方 MariaDB 镜像。

```sh
python3 mariadb/verify.py
```

脚本把程序和测试配置编译或写入临时目录，MariaDB 数据位于一次性容器的内存文件系统。新容器和测试服务只监听随机回环端口。脚本只管理本次创建的容器及进程。测试账号只在 `tinode_probe` 内创建，`tinode` 只执行握手和空库检查，原有适配器测试使用第三个隔离库 `tinode_test`。整个演练结束后临时库随容器销毁。

在本次验证的版本，应看到 55 项适配器测试通过、`Chinese text and emoji OK`、13 张表、数据库版本 116。最后一个库的主题统计为 1、1，用户、认证记录、消息、订阅、上传文件计数均为 0。

## 根据现有配置生成候选文件

`prepare.go` 使用项目已有的 `jsonco` 解析器读取带注释的配置。它只写指定的新文件，不连接数据库。应当在目标主机使用真实运行配置，密码从标准输入传入。不要将密码、候选配置、旧配置或备份加入 Git。构建 Linux amd64 版本可在 Tinode 工程根目录执行以下命令。

```sh
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -mod=readonly -o /tmp/tinode-prepare-mariadb ./mariadb/prepare.go
```

以下仅为回环模式示例，不适用于未发布端口的 CRM 容器。假设已确认本机数据库监听 `127.0.0.1:33308`，数据库和账号均为 `tinode`，运行目录为 `/opt/tinode`。管理员预先准备仅自己可读的密码文件、独立空的上传目录和候选输出目录。正式部署前需验证实际路径和端口。

```sh
umask 077
/tmp/tinode-prepare-mariadb \
  -config /opt/tinode/tinode.conf \
  -out /opt/tinode/tinode.mariadb.conf \
  -addr 127.0.0.1:33308 -database tinode -user tinode \
  -uploads /opt/tinode/uploads-mariadb \
  < /run/tinode-mariadb/app.password
```

候选文件权限为 0600，默认归执行者所有。必须让 Tinode 的运行用户可读。生成过程保留客户端 API 参数、网络与注册策略，数据库配置仅保留连接池设置并重写为 `mysql` 适配器、MariaDB 地址、`ParseTime=true`、`utf8mb4_0900_ai_ci`。工具为全新库生成独立的 `uid_key` 和令牌密钥，旧登录会话不能复用。只在新库首次启用前生成一次，后续保留配置和密钥。基于对象存储的部署应先单独规划文件隔离。

## 初始化和切换边界

1. 只针对确认不存在的新库，给专用初始化账号授予目标库的 SELECT、INSERT、UPDATE、DELETE、CREATE、INDEX、REFERENCES。运行账号只保留前四项。使用与服务配套的 `init-db`，临时初始化配置只换账号和密码。不要提前建立空数据库。不要加载示例数据。
2. 用运行账号执行 `/opt/tinode/init-db --config=/opt/tinode/tinode.mariadb.conf --no_init` 验证版本。只有在确认版本和空库计数后才可以切换。核验时不加任何重置或升级参数。
3. 单独备份原配置和启动依赖。检查应用握手、数据库连接与业务库状态，再开放流量。如需回退，恢复原配置、原启动依赖，并保留两边的数据。
