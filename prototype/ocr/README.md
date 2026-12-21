# TaxPearls 本地 OCR

正式三件套上传开启 OCR 后，先尝试原生 PDF 提取。需要 OCR 时，应用通过标准输入调用 material_worker.py。扫描发票与科目余额表使用中文识别及 V5.2 复读金额，低清或勾稽异常时增加局部锐化，对仍有疑问的区域按需调用英文识别，每页最多重读 12 处。增值税申报表沿用专用网格解析。所有 OCR 候选仍需对照原件确认，空白不补零。清洗、脱敏、问答和银行流水仍为独立实验。

## 正式材料服务配置

在服务所在环境安装独立依赖，设置 TAXPEARLS_OCR_PYTHON 为 Python 3.11 的绝对路径，或使用本目录的 .venv。每个应用进程首次需要识别时启动一个常驻子进程，串行收发 PDF 和页码。每页关闭文档并清空中英文裁剪缓存，保留推理会话。单页处理超时 60 秒，异常页须核对，下一次请求重建进程。本地模式失败不自动转云。未配置且没有 .venv 时沿用原视觉模型路径。此开关只影响三件套 PDF 的 OCR，其他佐证和 AI 映射不变。

### Docker 部署

应用镜像只复制运行文件白名单和权重。Python 3.11 与主应用的 Python 3.13 分开。沿用正式应用的 Compose 环境变量和单进程配置，额外指定版本化的 TAXPEARLS_OCR_VOLUME。宿主机已有 /opt/taxpearls-ocr/env 和 /opt/taxpearls-ocr/python，虚拟环境内的解释器链接必须在该路径下有效。部署脚本仅复制这两个目录到新的本机卷，在无网络的只读容器内以应用用户加载模型。已有卷不会被覆盖。只使用已核验的运行环境，勿将密钥和样本放入运行目录。

~~~sh
export TAXPEARLS_OCR_VOLUME=taxpearls-ocr-py311-v1
docker compose -f compose.yaml -f compose.ocr.yaml build taxpearls
sh scripts/provision_ocr.sh
docker compose -f compose.yaml -f compose.ocr.yaml config -q
~~~

运行检查通过后，正式发布时沿用相同的两个 Compose 文件及卷名。机器上已有验证过的同版卷时跳过创建。4 核机器上默认使用 3 个中文识别推理线程，可用 TAXPEARLS_OCR_THREADS 调整到 1 至 3。部署后用合成扫描件确认 parts 中 ocr_engine 为 local。回滚使用原镜像与对应的只读卷，保留业务数据卷。不要仅撤掉 OCR 覆盖文件来处理本地故障，否则会恢复原视觉模型路径。

## 本地运行

从完整仓库的 prototype/ocr 目录用 Python 3.11 单独安装，保留根目录的 src、webapp 和 samples。依赖清单已列出 CPU 运行环境，用 --no-deps 避免额外安装带图形界面的 OpenCV。Windows 激活脚本为 .venv\Scripts\Activate.ps1。

~~~sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install --no-deps -r requirements.txt
python -X utf8 -m unittest discover
python -X utf8 make_field_samples.py
python -X utf8 admission.py field_samples/service.pdf field_samples/split.pdf field_samples/statement.pdf --out output/demo
~~~

生成器写入 field_samples，默认生成四类模拟扫描件。缺少可选的原版式样本时会跳过 vat 和 ledger。处理自己的材料时将命令中的 PDF 路径换成获准测试的文件，输出目录必须是新目录。可传 --company、--tax-id、--start、--end 核对主体与期间，未提供时可能进入复核。命令参数、控制台、输出文件及来源证据可能包含敏感信息，请保存在受控环境内。

## 处理与核对

- admission.py 逐页分流，单文件上限 50 MiB、100 页。原生文字层按坐标提取，扫描页使用中文 RapidOCR 和 ONNX Runtime CPU。工作区文件锁限制同时运行的任务。只需原文和坐标时可单独运行 python main.py 文件.pdf --out output/text。
- pages.py 组织发票、余额表、申报表和银行流水识别。申报表使用两份 JSON 网格和表头信息，陌生版式可能无法识别。models/digits.onnx 为合成字形训练的数字模型，train_digits.py 仅供离线训练，另需 PyTorch 和 ONNX。
- 编号 JSON 保留逐页结果和来源。review.json 记录候选与暂缓原因。候选不代表三件套齐全，complete 保持 false。申报主体、期间及跨材料一致性仍需核对。
- materials.json 按 taxpearls.material-data.v1 输出发票明细、余额表科目和申报表单元格。银行流水仅供辅助审查。发票扩展中的整票合计不可按行重复加总。被拦截的标准金额置为 null，查看 quality.withheld_fields 和来源字段，不可按零计算。

## 历史验证摘要

以下为独立实验的分组记录。原始文件和逐项标签不随仓库发布。计时不含安装和模型初始化，设备、样本和计时范围不同。

| 样本及环境 | 复核前命中 | 平均秒/页 | 限制 |
| --- | --- | ---: | --- |
| 本机原生数电普票 6 张 | 非空字段 96/96 | 0.0154 | 均为单条明细 |
| 同组模拟扫描 | 非空字段 96/96 | 1.769 | 最慢 2.130 秒 |
| 同组模拟低清 | 非空字段 89/96 | 1.441 | 数值金额 30/30，文字仍有错误 |
| 4 核 4 GB 模拟十一列余额表 | 每轮金额 214/214 | 1.832 | 两页重复五轮，仅 5/10 页在两秒内 |
| 同服务器模拟申报表 22 页 | 金额 749/749 | 0.613 | 标准金额保留 737 项 |
| 同组低清申报表 | 金额 716/749 | 0.835 | 整页金额暂缓，标准金额保留 0 项 |

普票按独立文字层参考核对，计时含审查与内存映射。同票不同画质可复用识别器，样本参与过调优。服务器使用两线程，表单计时含识别与审查，未含导出。低清申报表有 5 处负号丢失，单凭置信度无法保证金额准确。上述结果不能推断陌生版式、真实纸质扫描或并发性能。

Linux 在生成样本后可运行 python auto_bench.py trial .，从 output/trial/score.json 查看逐页误差、耗时和资源记录。python return_bench.py forms scan low 需要另备 samples/returns/ 下的单页 PDF 与同名 JSON 字段真值，文件名以连字符和表型代码结尾，例如 office-G.pdf。每次测试请换用新的结果目录名。

## 随附的第三方模型

以下三个 ONNX 文件来自 [rapidocr-onnxruntime 1.4.4](https://pypi.org/project/rapidocr-onnxruntime/1.4.4/)，由 [RapidOCR](https://github.com/RapidAI/RapidOCR) 分发，原始模型来自 [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR)。文件未经修改，按 [Apache 2.0](models/LICENSE-Apache-2.0.txt) 随附，与本项目自训练的 digits.onnx 分开标注。

通用 OCR 和金额识别均显式从本目录的 models 加载所需权重。仍需安装运行依赖。方向分类模型随包提供，正向页面识别时可跳过分类。

| 文件 | SHA-256 |
| --- | --- |
| ch_PP-OCRv4_det_infer.onnx | d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9 |
| ch_PP-OCRv4_rec_infer.onnx | 48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b |
| ch_ppocr_mobile_v2.0_cls_infer.onnx | e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c |
| [en_PP-OCRv5_rec_mobile.onnx](https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/PP-OCRv5/rec/en_PP-OCRv5_rec_mobile.onnx) | c3461add59bb4323ecba96a492ab75e06dda42467c9e3d0c18db5d1d21924be8 |
| v52/amount.onnx（自训） | 5f9e27572ac6ba573c663612d50da312b479fd9c66d63e88fdf4038ab3b59f24 |

英文识别权重来自 RapidAI 分发的 PaddleOCR，沿用 Apache 2.0 许可。v52 仅包含数字推理代码、权重和校准参数。执行 python -m unittest discover 验证。裁剪基准 blur_bench.py 和 joint_crops.py 使用 Windows 测试字体，输出文件名作为第一个参数。

## 三入口清洗验证

在仓库的 prototype/ocr 内运行，保留根目录 src 和 samples。仅在原型内调用 src.workbooks 的受限工作簿读取与 src.financial_import 的数值、单位工具。安装本目录最新 requirements.txt 后可直接运行。

~~~sh
python -B -X utf8 admission.py <文件.xlsx或文件.pdf> --out output/check01
python -B -X utf8 compare_cleaning.py
python -B -X utf8 compare_cleaning.py <本地合成申报样本目录>
~~~

admission.py 为本地候选提取入口，命令行阻止 Python 的常见网络连接、解析和子进程调用。它没有调用模型服务，这一限制不替代操作系统网络隔离。程序不会为正式项目关闭或更改任何服务。原型输出包含来源证据，须留在受控环境内。

- XLSX 支持已识别的科目表、发票表头及按表名、行次和项目排列的申报矩阵。发票头信息以两列键值放在明细表头前。未验证公式、数值型长票号和未知结构转复核。旧版 XLS 和任意软件的多层表头不在本轮验证范围内。
- PDF 先匹配文字层和已知表头，图片页按本地识别结果处理。扫描件从页首读取单位，未确认、冲突、外币或无法精确换算到分时，不将金额当作可用值。份数、税率、数量和单价单独处理。
- 输出沿用 taxpearls.material-data.v1。context 保留来源单位、倍率和标准单位。balance 扩展保留期初方向、年初余额和累计借贷。quality.field_states 区分 present、missing、invalid、withheld。source.fields 保留位置、原值和适用的候选、置信度、拦截原因及整数分。记录始终等待来源复核，allow_calculation 为 false。

### 本机合成对照结果

默认使用仓库合成余额表 XLSX 与 PDF，以及进销项各两张 PDF 的文字底稿生成的 XLSX。可选目录需要 office-G、office-G2 同名 PDF 和 JSON 标注，申报矩阵从标注生成。扫描件由对应原生页栅格化生成并断言无文字层。临时文件自动清理。

| 材料 | 每入口记录 | 非空字段 | 空字段 | Excel 秒/表 | 原生秒/页 | 模拟扫描秒/页 |
|---|---:|---:|---:|---:|---:|---:|
| 十一列余额表 | 30 | 390 | 270 | 0.022 | 0.016 | 2.294 |
| 销项发票 | 4 | 80 | 28 | 0.005 | 0.010 | 1.978 |
| 进项发票 | 4 | 80 | 28 | 0.005 | 0.008 | 1.451 |
| 一般纳税人主表 | 121 | 298 | 65 | 0.013 | 0.102 | 2.943 |
| 附列资料二 | 79 | 189 | 48 | 0.011 | 0.083 | 1.677 |

Windows Python 3.11 CPU 单轮，含文件读取、按需模型加载、清洗、初筛、哈希及内存导出，复用识别器，排除样本生成和写盘。字段按记录出现次数统计，包含重复票头、申报行名等。逐项比较字段值、状态和上下文，差异为零。账套和企业名称在两份原件含义不同，分别保留并排除在对照外。来源坐标、置信度及文件级复核原因不要求相同。申报表另核对标注。额外使用首 15 行余额表，万元换算和无单位暂缓均逐项一致，缺单位时三入口各拦截 105 个金额。

## 混合来源试算

在本目录用 Python 3.11 运行。试算需要明确任务税号和期间。admission.py 同时输出原始清洗记录 materials.json 和候选试算 preview.json。后者记录每个科目、每张票、每行明细对应的来源 ID，文件 ID 和页面或单元格可在前者追溯。原件、复核状态和正式数据均不修改。试算中包含尚未确认红字、作废状态的候选，不能作为申报金额或抵扣结论。

~~~sh
python -B -X utf8 compare_sources.py
python -B -X utf8 compare_sources.py <含office-G和office-G2的本地合成申报样本目录>
python -B -X utf8 admission.py <材料路径...> --company <企业名称> --tax-id <税号> --start 2026-09-01 --end 2026-09-30 --out output/mixed01
~~~

- 复用 src.core_dedup 的身份和版本分类，试算在独立副本上执行，不使用正式任务索引。限本批次，不跨历史任务写入。不同账套、辅助核算、部门、客户、项目和币种分开处理。仅一份具名账套与缺账套编号的来源合并时，还要验证税号、期间、全表科目和维度集合以及各字段值。未具名账套的同范围同内容副本仍需人工确认归属。
- 当前科目字典覆盖样本及相关科目，支持数字分级与点、短横线分隔。核对最近上级的期初、本期借贷和期末后只汇总末级。父子不平、疑似直接过账、未知编码或名称冲突暂缓试算。正式指标复用 src.config.ACCOUNT_MAP 和 src.loader 的口径，缺项返回空值并列明缺少的科目。
- 发票按票号、必要的旧票代码和购销双方核对。明细行号沿用原型抽取顺序，不按同金额合并。兼容仅含票头的键值式 XLSX，一张票一个工作表，需有票号、日期、双方税号、金额合计、税额合计和价税合计。明细行逐项对照，三项合计按分校验。冲突或缺行时暂缓整批票款汇总，作废票保留但不加总，红票保留原符号。不能仅凭材料断定未上传的整票都已齐全。
- 本次合成底稿先测原有 4 张，再测全套 22 张。每组分别运行单独 XLSX、原生 PDF、纯图片 PDF、三路混合、再叠加整票汇总，共十组。全套混合含 90 条科目来源、132 条发票行来源和 22 条整票来源，244 个来源 ID 全部核对。得到 14 个总科目、16 个末级科目、22 张发票和 44 条明细。期初借贷各 250 万元、本期各 477.7 万元、期末各 415.7 万元。销项不含税 120 万元、税额 15.6 万元，进项不含税 70 万元、税额 9.1 万元。缺少 6051、6402，完整营业收入与营业成本指标暂缓。重新导入、倒序、抽掉一行明细、改动一个来源金额均通过预期检查。
- 申报表按主体、期间、表型、行次和列口径比对。合成主附表未提供可核实的主体及期间，保留来源并暂缓合并，未纳入上述 244 条。已用独立字段用例核对同栏去重和不同栏分离。

### 主体、期间、完整性与字段试算

admission.py 另写 readiness.json。原始 materials.json、初筛 review.json 和未准入的试算 preview.json 各自保留。只有 readiness.json 的 fields 下 eligible 为 true 的值可用于本地核对。complete 只说明已满足本次指定的材料清单和必填栏要求，不能据此认定申报无误。正式计算始终关闭。

可选参数 `--controls 已核对清单.json` 读取独立核对证据，字段结构见 readiness.py 的 Controls 和 compare_sources.py 的 synthetic_controls。清单由可信的本地核对方提供，不能让上传者自行声明，也不能由同一批识别结果反推。此原型只核对清单与来源的对应关系，未实现签发或审批。省略清单时，按下面的原件证据自动核对。

- scope 与任务四项一致，reviewed 为已核原件的 SHA-256 列表。按发票本企业一方和开票日核对，账表、申报表要求整段期间一致，暂不拼接多月、跨期或多账套。税号匹配且已核原件时允许余额表缺企业名称，不把账套名称当作主体证据。已有名称或税号冲突不能用清单覆盖。
- book 要求独立导出科目清单、本期借贷控制数、账表层级及平衡均通过。只有 excludes_inactive 为真且 confirmed_inactive 逐项证明的缺失科目才按本期借贷发生额为零试算。保留 zero_movements 标记，不补期初、期末或原始记录。若仅缺少某指标的科目证明，只暂缓该指标。全表结构错误或控制数不符仍暂缓整账。
- registers 分进销项，按完整票号清单、红蓝作废状态和不含税金额、税额分别核对。旧票使用代码加英文冒号再加票号。无票须有明确空清单和零合计。required_forms 和 required_cells 约定适用主附表及必填栏次。confirmed_vat_scope 仅用于另有证据核实归属和期间的申报文件摘要。空白保持未知，显式零保留，冲突栏次单独暂缓。
- 带合成申报目录运行 compare_sources.py 会同时核对 Excel、原生 PDF、图片 PDF 及混合上传。测试清单模拟独立证据。样本中主附表用于验证栏次和归属处理，未与账票构成真实的同企业申报闭环。四组各有 4 个账面指标、6 个发票汇总字段和 90 个有效申报栏次一致，另有 110 个空栏。这组结果使用了独立核对清单。仅确认 6051 时收入可试算，成本仍待确认 6402。

### 不提供外部清单时的自动审查

仍需提供目标企业、税号及检查起止日。运行上面的 admission.py 命令并省略 --controls。materials.json 中每个来源的 checks 留存页序、读取方式、表头或备注提取值和合计校验。readiness.json 的 mode 为 embedded，tickets 中的 observed_totals 只表示已核实票面状态的上传批次小计。字段级试算看 fields，整套结论看 complete。材料内部一致性不能证明原件真实，也不能替代税务系统查验。

- 余额表复用合计行与总科目校验、父子层级及试算平衡。若要自动按零发生处理，还需在同一份导出中读出全部科目范围、隐藏本期零发生额的选项、匹配的科目数和明确的本期零发生额科目编码。单有借贷相等、上月无发生额等字样不够。
- 发票读取红字状态、作废状态或发票状态。支持已知模板的备注区和 Excel 键值行。全期汇总需在表头明确写出方向、期间、发票份数、不含税金额和税额。自由备注不作为全月控制数。份数包括作废票，金额不含作废票。
- 申报表按表头税号、名称、税款所属期和本期报送表单核对。PDF 期间复用正式项目的 financial_import 和 periods。当前支持的结构化表头写法见 compare_sources.py 的 verify_embedded_exports。扫描件仅使用局部识别结果，未识别到的元数据保留未知。
- 未改动的合成案例在四种组合下均只放行账面销项和进项税额两个指标。PDF 与图片版均取得 22 张状态，原始 Excel 转换样本未保留此列。全期汇总、零发生证明和申报所属信息不齐，全套暂缓。另以同一组数值生成带完整表头的 Excel 对照副本，无外部清单可通过 100 个字段，另外 110 个空白栏保持未知。对照副本仅测试支持的格式，不能替代原始材料的审查结果。

### 三件套交叉核对与异常分流

admission.py 同时生成 cross_checks.json。facts 记录准入值及原始记录 ID，checks 给出两侧、比较依据、状态和按分计算的左减右差额，actions 列出需要补证、核对来源、解释业务差异或进一步复核的项目。只用于本地检查，不修改原始金额、准入状态或正式项目。整套材料覆盖完整与金额一致分别判断。

- 当前按完整自然月核对 G 主表及 G2 附表二。账面营业收入、销项发票不含税额、主表第 1 栏适用税率销售额分别保留。销项税额与进项税额分别对照主表第 11、12 栏。一般项目与即征即退本月数必须都有值才能合并，空白不补零。主表进项税额与附表二第 12 栏税额核对，主表一般项目第 19 栏复用现有第 11 栏减第 18 栏公式。跨期、其他表型不套用这些月表公式。
- 账票差额只提示解释。购进票面税额和当期抵扣可能不同。只有核对方确认本期销项不含税金额与第 1 栏合计口径一致，并在已核对来源绑定的 Controls 中设置 sales_comparable 为 true，才调用正式项目 vat_reconciliation.assess 比较这两项。正差进入 risk_review，仅为复核线索。其余差异仍保留来源和原因。
- 扫描件有坐标、单位且金额被暂缓时，每页最多重读 12 个局部区域。候选保存在原始字段证据 second_read 下，不自动覆盖或解禁。主体冲突、缺材料、识别不确定、业务差异分别处理。
- 带申报样本目录运行 compare_sources.py。原始样本的申报值是独立生成的识别测试数据，缺乏完整审查依据。另在清洗记录副本中构造对齐及一分钱差异，并模拟核对证据。这些对照只验证判断逻辑，不能证明真实企业账票申报一致。

## 身份脱敏与问答验证

身份脱敏仅在显式调用时运行。原始材料和清洗结果仍包含真实字段。问答使用本地模拟响应，未接入正式 AI 传输层。

### 身份字段可逆替换

从本目录运行 `python privacy.py <materials.json> <新目录>`。先通过环境变量 `OCR_TEST_MAPPING_KEY` 提供独立随机 32 字节密钥的标准 Base64 编码。使用测试专用密钥，分开保管，丢失后无法从映射恢复。仅处理本地 material-data.v1，沿用正式项目的 token、canonical 及敏感存储 Codec，使用独立加密上下文，不访问数据库。

- `identity.json` 是字段白名单预览，仍含真实金额、税率及部分财务特征，仅供本地测试。每次运行重新编号。同一任务按规范化税号关联购销双方，名称只在对应唯一税号且无冲突时补关联。冲突计入 conflicts。相同人员姓名的编号仅表示文本相同。标准科目和已知申报栏次可保留，商品名、科目名和备注使用下方的受限文本预览。原始证据和非白名单字段不进预览。
- `mapping.enc` 保存编号对应的原始写法和按字段位置恢复所需的私有数据，包括被省略的证据。程序在写入前验证完整 JSON 往返。调用 `privacy.restore(view, encrypted_text, key_bytes)` 在本地内存还原，`privacy.resolve(view, encrypted_text, key_bytes, ref)` 只解析唯一原文的编号。预览变动、错配密钥或任务时拒绝还原。原始输入和上游输出文件保持原样，仍须保护。
- `python -m unittest test_privacy` 测试冲突和完整性。用 `python compare_privacy.py <申报样本目录>` 复跑 compare_sources 的合成材料，按来源及混合批次核对。此流程不调用模型服务，也不授予上传或计算权限。

### 分析请求的统一入口（离线模拟）

OCR、清洗、主体期间核对、去重和勾稽都使用本地原值。每个任务新建一个 PrivacyService，在该任务的多轮调用中顺序复用。只在组织分析请求时做投影。以下写法只记录本地 JSON，不访问 AI 服务。

```python
from privacy import PrivacyService
from readiness import assess
from cross_checks import reconcile

privacy = PrivacyService(key_bytes)
sent = []
report = reconcile(data, assess(data))
privacy.dispatch(report, sent.append)
# 仅在明确需要分析购销关系时提供选定的交易
privacy.dispatch({"relationships": selected_edges}, sent.append)
# 按需选择业务片段，可在行中附带结构化主体用于本地匹配
privacy.dispatch({"business": [{"item_name": "*现代服务*软件开发服务", "remarks": "尚未验收"}]}, sent.append)
```

- dispatch 只交给接收函数一段校验过的 JSON。勾稽结果仅有指标、左右两侧、比较口径、状态。交易关系仅有购销方编号和可选发票编号。税号用于本地匹配。人员、联系方式、备注、文件、真实金额、原始证据和密文均不进这两类请求。该接口没有开放通用文本消息或附件，也不会替代主体、期间和计算准入检查。
- 普通字典、列表、嵌套 Pydantic 模型统一调用 `packet = privacy.mask(data)` 做本地预览，`privacy.restore(packet)` 恢复 JSON 数据，`privacy.resolve(ref)` 查询唯一原值。Pydantic 按 JSON 表示还原，不重建 Python 对象。跨进程保留旧的 restore/resolve 文件接口。服务只在本进程当前实例内延续编号。
- 现有字段按 privacy_fields.py 处理。新模型可在字段上声明 `Field(json_schema_extra={"privacy": "person"})`，嵌套容器用 nested。字典可在创建服务时通过 `rules={"director": "person"}` 一次声明。未声明的陌生字段保留于本地恢复数据。新增字段声明不会自动获得外发权限。

#### 自由文本的使用边界

商品名、发票备注、科目名、辅助核算名称和摘要复用同一个 free_text 策略。先收集整批结构化身份，再匹配文本中最长的已知名称或编号。清除零宽字符并统一全半角后仅保留词表中的业务用语、分隔符和识别到的带单位数值。未知片段显示为〔已隐去〕。完整原文及空格、标点仍可通过 restore 恢复。结构化金额和比例沿用原规则。

只有显式的 business 分支会提供业务片段。该分支再次过滤编号及数字。出现指令特征、超长文本或整行无可识别业务词时阻止请求。片段可能省略修饰语，不能作为完整交易描述或直接用于计算。新增业务术语统一维护在 privacy_text.py，字段名称维护在 privacy_fields.py。回归脚本先核对原样本，再用清洗记录副本构造混合敏感文本，后者只验证脱敏，不代表真实备注的提取率。

#### 问答脱敏（仅进程内模拟）

在本地主体、期间和权限核对后，用同一个实例和该任务的材料包开启对话。调用 start_chat 会重置上一个对话。下面的接收函数只返回模拟回答，实际接口约定接收序列化的 messages 并同步返回纯文本。

```python
privacy.start_chat(privacy.mask(data))
answer = privacy.dispatch("我们公司的发票有什么风险？", lambda request: "请核对合同")
```

- “我司”绑定任务主体，客户和供应商依据材料中的购销方向区分。指代缺失或有歧义时先在本地报错。明确提到的新有限公司名称可暂用对话内待核编号，不写入正式主体数据。
- 模拟回答应原样引用消息中的【编号】。仅还原本次请求内的有效引用。最近六轮只回传脱敏问题和通过词表检查的回答，其他回答只保留已验证的引用或答复标记。显示用的还原文本不作为下轮输入。
- 本版限定常见中文财税问句。无法识别的表述可能被阻止，未登记的数字和英文串可能被隐藏。它只测试身份替换和上下文关联，不提供财务计算、真实模型回答、跨进程对话恢复或生产权限控制。用 python -m unittest test_privacy_chat 验证。
