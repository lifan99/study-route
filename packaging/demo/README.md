# 部署只读展示

这个镜像用一个临时的**共享样例（只读）**工作区展示页面。重启会重新创建样例。
访客不能发送聊天、上传资料或保存修改。要使用个人资料和真实模型，
按[个人实例说明](../../README.md)安装。

使用 Linux、Docker Engine、Compose v2 和 Python 3。
[Compose 配置](compose.yaml)只将端口绑定到本机回环地址。
不要把个人数据目录挂到展示容器，也不要传入密钥。
展示镜像不包含个人检索组件、评测工具或浏览器。

## 选择构建方式

### 从源码构建

在仓库根目录执行。构建过程会访问 Docker Hub、npm 和 PyPI。
用提交编号区分镜像版本。构建前先确认要发布的修改已提交。

```bash
export STUDYROUTE_DEMO_TAG="$(git rev-parse --short HEAD)"
docker compose --env-file /dev/null -f packaging/demo/compose.yaml build demo
```

### 从离线包安装

使用匹配架构的离线包。先对照发行方提供的 SHA-256 核对压缩包，
再解压到新目录。进入包含 `SHA256SUMS` 的目录，验证文件并载入镜像。

```bash
sha256sum -c SHA256SUMS
docker image load -i image.tar
```

根据加载输出设置 `STUDYROUTE_DEMO_TAG`。例如，若输出的镜像名为
`studyroute-demo:rc-8240ee0`，执行 `export STUDYROUTE_DEMO_TAG=rc-8240ee0`。
离线包不需要构建源码。

## 启动和验证

在刚才的目录和终端执行。默认项目名为 `studyroute-demo`。
如果同名服务正在运行，先核对它的用途。需要另起实例时，换一个端口，
并给每条 Compose 命令加上相同的 `-p` 项目名。

```bash
export STUDYROUTE_DEMO_PORT=18787
docker compose --env-file /dev/null -f packaging/demo/compose.yaml \
  up -d --no-build --pull never --wait --wait-timeout 60
python3 packaging/demo/smoke.py --port "$STUDYROUTE_DEMO_PORT"
```

[宿主机检查](smoke.py)输出 `OK` 后，打开[本机展示](http://127.0.0.1:18787/)。
确认只有一个只读样例，**新建聊天**不可用。更换端口后同时修改浏览器地址。

| 现象 | 如何处理 |
| --- | --- |
| 找不到镜像 | 核对加载输出、标签和 Docker 上下文。不要让离线安装自动拉取 |
| 容器健康但页面打不开 | 检查宿主机映射、端口占用和浏览器地址。容器内检查不验证宿主机端口 |
| 能写入、能访问私有工作区或模型已启用 | 停止展示，核对镜像和环境变量。检查 `STUDYROUTE_SHARED_DEMO=1` 与 `STUDYROUTE_LOCAL_FOLDERS=0` |

## 从另一台电脑查看

保留服务器上的回环绑定。在自己的终端打开 SSH 转发，将 `user@host`
换成实际登录地址。保持终端连接，再打开上面的本机展示地址。

```bash
ssh -N -L 127.0.0.1:18787:127.0.0.1:18787 user@host
```

这个配置不提供公网登录或多用户隔离。直接使用外部 Host 会被拒绝。

## 停止和回退

确认当前目录、项目名和端口对应本次展示，再执行下列命令。

```bash
docker compose --env-file /dev/null -f packaging/demo/compose.yaml down
```

升级前保留原包、镜像标签和配置。需要回退时，停止当前展示，
从原发行目录重新加载旧镜像，设置对应标签，再执行启动和验证步骤。

## 公开展示

启动时，真实应用在临时目录中创建公交换乘讲义、标为预置的问答、可回到原文的引用、
复习笔记、练习表和学习目标。讲义不是个人数据，回答不是在线生成；不需要模型密钥。
每次重启重新创建这份样例。

使用与个人站不同的 HTTPS 域名，单独反向代理到演示容器的回环端口，将上游 Host 设为
localhost。不要接入个人站、个人存储卷、密钥或账户。无需在云防火墙公开容器端口。
域名接入前可先从回环地址验收，不要为此改动个人站的认证。
