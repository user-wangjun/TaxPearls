# TaxPearls 本地 OCR 验证

独立命令行实验，仅用于材料初筛和人工核对。正式应用不加载这里的模块，根目录依赖不变。现有 Docker 构建排除 prototype 目录。无云端 OCR、LLM 调用和自动脱敏。

## 本地运行

在本目录用 Python 3.11 单独安装。依赖清单已列出 CPU 运行环境，用 --no-deps 避免额外安装带图形界面的 OpenCV。Windows 激活脚本为 .venv\Scripts\Activate.ps1。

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
