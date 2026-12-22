# StudyRoute 访客试用

匿名浏览的是独立只读样例。不用账号，也没有公用模型额度。点「使用自己的 API Key 试用」可启动空白的临时工作区。密钥仅送入本次 Agent 进程内存及固定 DeepSeek 接口；不要在聊天中粘贴密钥。关闭标签页不等于退出，点击「管理或退出试用」可立即停止任务并删除工作区。连续 15 分钟没有写操作、满 30 分钟、进程退出或容器重建，同样会结束试用。仅提供普通对话和本地资料，试用不开放任意服务商、外部网页或服务器目录。占用席位时其他人仍可浏览只读样例。

## 运行

使用带项目 Python 依赖、当前源码和前端构建产物的演示镜像。Python 在镜像内可导入 study_route.showcase，访客静态文件位于 /app/public-web。配合 packaging/demo 的独立只读样例（宿主机只提供 /srv/studyroute-public-demo/socket/app.sock）。以 10001:10001 为属主准备 /srv/studyroute-visitor/ingress 和 /srv/studyroute-visitor/provider 两个独立目录。设置 SHOWCASE_IMAGE 和独立的 SHOWCASE_ORIGIN 后，从本目录运行 docker compose up -d。不要挂载个人工作区、Docker socket、个人配置、密钥或其他模型连接。

访客服务无 IP 网络，仅通过 Unix 套接字读取演示或请求固定模型；供应商容器只允许固定 HTTPS 地址的模型核验和对话请求，不监听 TCP，不接受自定义 URL、任意模型或重定向。访客数据只存放在限制大小的临时内存卷。两个容器均无公开端口。小服务器限制一个活跃试用，不让不同访客共享可写资料库。

使用独立域名和有效 TLS 证书的前置代理，保留原始 Host，仅转发至 /srv/studyroute-visitor/ingress/app.sock；不得改变私人站点配置。域名和 TLS 未就绪时，仅验证 Unix 入口。不要对请求正文、Authorization、Cookie、模型输入或输出开启调试日志。发布后用两个独立浏览器检查退出、只读样例及工作区隔离。单元验收 tests/test_visitor_entry.py 使用模拟供应商，无真实收费调用。

### 离线验收

tests/e2e/visitor_showcase_fixture.py 配合 tests/e2e/visitor_showcase.mjs 可在本地 TLS 回环地址重跑桌面和手机浏览器验收。证书与私钥均在本地临时目录生成，不提交。浏览器测试只接受 localhost，使用合成的供应商和 Key。实际供应商账户可用性及账单不在该验收范围。
