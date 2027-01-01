StudyRoute 个人学习 Beta · Windows x64

把整个 ZIP 解压到可读的文件夹。双击 Start-StudyRoute.cmd，浏览器会打开 StudyRoute。保留启动窗口，退出时在窗口按 Ctrl+C。解压目录中的 samples 含可试用的讲义。学习数据默认保存在 %LOCALAPPDATA%\StudyRoute。

升级已有工作区

先关闭服务，备份原数据目录（包括工作区文件）。原环境变量的前缀统一改为 STUDYROUTE_。
当前数据库名为 study-route.sqlite3。遇到旧数据库或新旧文件并存时，请保留原目录，另选空目录启动。
本版不再提供原地改名命令。以下示例在新的空目录开始学习，不带入旧资料。
Start-StudyRoute.cmd --data-dir "D:\NewLearning"
以后继续使用同一目录，不要删除原目录中的 SQLite 日志文件。

启用 AI 辅导

如 StudyRoute 正在运行，先在原窗口按 Ctrl+C。双击 Start-with-model.cmd，按提示输入模型服务的完整地址、模型名称和密钥。密钥在控制台隐藏，只在当前进程内使用。若运营者已设置后端环境变量 STUDYROUTE_MODEL_BASE_URL、STUDYROUTE_MODEL、STUDYROUTE_MODEL_API_KEY，可直接使用 Start-StudyRoute.cmd。使用远程服务时，本轮学习输入、选定材料片段，以及相同选材版本下的近期对话会发往该服务。提交时选材或版本变化会开始一段新的模型对话，本机仍可查看旧记录。账单和服务可用性由所选服务提供方决定。

讲义、课件和数据表

从材料区可导入 PDF、TXT、Markdown、DOCX、PPTX、XLSX、CSV、TSV、EPUB、PNG 和 JPEG。每份最多 24 MiB。文本笔记以 UTF-8 保存。点击回复中的引用，可核对原文件行、Word 正文、幻灯片、表格或电子书章节；也可下载当时使用的原件。Word 和幻灯片提供内容与位置视图，原始排版可在对应应用中打开。

复杂 PDF、扫描页和照片

导入讲义后点“查看解析情况”。工作台给出需要复核的页和区域。引用可以打开对应版本的整页和原文区域。规则表格的行列标题随引文保留；排版关系无法确认的公式或表格会标出供复核。

需要查看扫描文字时，打开对应页或照片，选好区域后点识别按钮。它使用这台 Windows 已安装的中文或英文 OCR 语言包，在本机识别。草稿不加入助教判分依据。如果系统缺少语言包，工作台会显示提示。旧版导入的资料可以重新导入同一份原件，历史记录仍可回看。

学习记录

材料只支持部分目标时，工作台会标出覆盖情况，并保留这次解释。迁移题根据出题时的目标、题面与材料段落判读。若旧题的出题依据无法核对，原作答会保存在本机，工作台会请你在当前材料下另用一个情境来解释。

备份与恢复

关闭 StudyRoute 后，在解压目录的命令提示符运行。导出的 --data-dir 必须与启动时的数据目录一致。
下例使用默认目录。如果按上例使用 D:\NewLearning，请把导出命令里的 %LOCALAPPDATA%\StudyRoute 换成 D:\NewLearning。
将 D:\Backups 和 D:\RestoredStudy 换成自己的备份位置和空目录。请用新文件名，妥善保管包含学习记录和教材原件的 ZIP。

runtime\python.exe -X utf8 -m study_route.backup export --data-dir "%LOCALAPPDATA%\StudyRoute" --output "D:\Backups\study.zip"
runtime\python.exe -X utf8 -m study_route.backup restore --input "D:\Backups\study.zip" --data-dir "D:\RestoredStudy"
Start-StudyRoute.cmd --data-dir "D:\RestoredStudy"

便携包自带 Python、依赖和已构建页面。初始运行、资料搜索及已有记录的本地读取无需安装开发环境。

运行组件的授权随包保存在 runtime、各 Python 发行包的 dist-info，以及 third-party-notices 目录。

学习路径、练习和作品

进入项目后可先在“学习对话”导入资料，再到“学习路径与复习”创建知识点、讲解或先测。“练习题库”可选择题量、题型、难度和仿题模板，重开后仍可续答。复习日期由服务端依路径时区计算。

“阅读与笔记”保存原件版本和选段，可批注、改写或回看笔记的旧版本。“学习活动与作品”可创建教材、分步解题、报告、图示和双人音频。选择活动后点击“执行下一步”，教材大纲需要确认。中断后从“已保存活动”继续。合成音频需要与文字稿语言匹配的本机语音，失败时可先阅读文字稿。备份同时保存作答、笔记修订、活动进度和生成的媒体文件。

工作区可通过 STUDYROUTE_ACTIVITIES 设置可用活动，逗号分隔 chat、solve、book、research、diagram 和 audio。研究默认使用所选本地材料；网页和论文检索各自需要服务端配置并在该次活动中选择。程序可以使用与工作台相同的本机 HTTP 接口，GET /api/projects/{项目编号}/capabilities 可查看已启用能力。

本地候选复验（在新目录解压，使用合成样本）

学习组织页可以排任务、看日历、收藏带版本的原文或作品、交接阅读位置。导入对话时填写来源，选择一份记录后才能在该上下文续聊。在学习组织页添加的记忆默认关闭，可随时查看、启用或清除。启用后，获准的聊天模型可按需使用。学习路径生成讲解时会沿用教学风格，不会自动附带记忆正文和来源。

任务路由文件由本机操作者显式启用。配置示例：
{"providers":{"local":{"url":"http://127.0.0.1:9010/v1","model":"local-fixed"}},"default":"local","tasks":{"activity_chat":"local"}}
在命令提示符运行 runtime\python.exe -m study_route.agent.routing --input routes-draft.json --output routes-active.json，再设置 STUDYROUTE_MODEL_ROUTES 为 routes-active.json 的绝对路径并重启。在供应商中可选填 key_env 指向形如 STUDYROUTE_PROVIDER_LOCAL_KEY 的进程环境变量。学习组织页的诊断显示由学习回合收到的 token 数，供应商未返回的用量和其他活动另行核对。模块启用状态及代码摘要可一并导出。

Backup-StudyRoute.cmd export --data-dir "D:\StudyRouteTest\learning" --output "D:\StudyRouteTest\copy.zip"
Backup-StudyRoute.cmd restore --input "D:\StudyRouteTest\copy.zip" --data-dir "D:\StudyRouteTest\restored"
从新目录启动以复核旧项目、材料与原件，再决定是否切换。原库可用于回退。

在独立 Windows 测试机，以解压目录为当前目录，逐项运行以下命令并分别保存输出。每次创建临时合成项目。浏览器路径换成本机实际安装位置。语音项需要已安装的两种中文声音；OCR 项需要英文识别语言包。
runtime\python.exe -X utf8 smoke.py .
runtime\python.exe -X utf8 smoke.py . --browser "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
runtime\python.exe -X utf8 smoke.py . --ocr
runtime\python.exe -X utf8 smoke.py . --audio
runtime\python.exe -X utf8 smoke.py . --audio --play-stop

单音色朗读在讲解页使用浏览器声音。双人文字稿可独立阅读。“--audio”分别让两种声音读同一句并比较解码后的 PCM，再解码整段对话。“--play-stop”在专用音频设备播放、停止并重播。现场记录声音是否能区分、停止是否及时。无引擎时应在活动中看到失败说明并可回读文字稿。语音输入、远程服务端音色选择另行定范围。
