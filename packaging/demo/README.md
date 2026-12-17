# StudyRoute 只读展示

用于在 Linux 上预览共享界面。服务只显示一个临时的“共享样例（只读）”工作区。重启会生成新样例。页面不能发送聊天、上传资料或保存修改。网页、API 和本机文件夹限制使用应用已有的共享展示模式。

镜像只包含前端产物、服务端和基础运行依赖，省略个人检索组件、评测工具和浏览器。请保留只读开关，不要传入模型密钥或挂载个人目录。需要真实学习和问答时，请使用独立的个人实例。

## 从源码构建

在包含 `packaging/demo` 的仓库根目录使用 Docker Engine 和 Compose v2 或以上版本。构建需要访问 Docker Hub、npm 和 PyPI。下面的版本号对应已经验收的应用提交。以后更改应用或打包配置时，请使用新的镜像标签。

```bash
export STUDYROUTE_DEMO_TAG=rc-8240ee0
docker compose --env-file /dev/null -f packaging/demo/compose.yaml build demo
```

## 用离线包安装

发布包适用于 Linux amd64。解包到单独的新目录，核对交接记录中的压缩包 SHA-256，再进入包含 `SHA256SUMS` 的目录。下面的步骤不会访问镜像仓库。离线包可直接启动，不含构建源码。

```bash
sha256sum -c SHA256SUMS
docker image load -i image.tar
export STUDYROUTE_DEMO_TAG=rc-8240ee0
```

## 启动与检查

在构建或安装步骤使用的目录执行。端口默认是 18787。若该端口被占用，请在启动前设置 `STUDYROUTE_DEMO_PORT`，并使用相同的检查端口。此命令会创建或更新名为 `studyroute-demo` 的 Compose 项目。若同名服务已经存在，请先确认它属于本次发布，或用 `-p` 另指定项目名。

```bash
export STUDYROUTE_DEMO_TAG=rc-8240ee0
export STUDYROUTE_DEMO_PORT=18787
docker compose --env-file /dev/null -f packaging/demo/compose.yaml up -d --no-build --pull never --wait --wait-timeout 60
python3 packaging/demo/smoke.py --port "$STUDYROUTE_DEMO_PORT"
```

检查脚本从宿主机请求前端、JS 资源和 API，核对样例隔离、模型关闭、写入拦截及非本机 Host 拦截。成功后在浏览器打开 <http://127.0.0.1:18787/>，确认页面显示“共享样例（只读）”且“新建聊天”不可用。容器内部健康检查不覆盖宿主机端口。

在远程服务器演示时，保持宿主机端口只绑定回环地址。在自己的电脑上使用 SSH 转发，将示例中的账号和主机换成实际值。

```bash
ssh -N -L 127.0.0.1:18787:127.0.0.1:18787 user@host
```

仍从本机地址访问。应用会拒绝外部 Host。此配置没有公网域名、访客鉴权或多用户隔离。

## 停止和回退

```bash
docker compose --env-file /dev/null -f packaging/demo/compose.yaml down
```

若启动时用了 `-p`，停止时也要带上相同的项目名。首次试用到这里即可。升级前请保留上一个离线包和镜像。要回退，停止当前实例，在旧发布目录重新执行对应的安装、启动及检查步骤。不要对个人资料目录做清理操作。
