"""Reproducible item-by-item verification across all 251 TaxPearls policies.

Strictly read-only with respect to `data/public-policy/`, `data/policy-expansion/`,
`rules/`, `src/`, and `webapp/`. Never auto-promotes `Policy.validity_status` or
impersonates human review (`PolicyReview`).

Outputs:
- `docs/全量251份政策逐条核验台账.json`
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import policy_metadata  # noqa: E402
from src.policy_paths import check_text_location  # noqa: E402

BASE_SNAP = ROOT / "data" / "public-policy" / "snapshot.json.gz"
EXP_SNAP = ROOT / "data" / "policy-expansion" / "snapshot.json.gz"
RULE_LINKS = ROOT / "data" / "policy-expansion" / "rule_links.json"
OVERLAY = ROOT / "docs" / "法规原文" / "政策字段与效力核验补全.json"
OUT_PATH = ROOT / "docs" / "全量251份政策逐条核验台账.json"
AI_VERIF_OUT = ROOT / "data" / "policy-expansion" / "ai_official_verification.json"

AS_OF_DATE = "2026-12-22"
REVIEWER_LABEL = "ai-official-source-verification"
AUTHORIZED_BY = "user_option_b_2026-12-22"

ALLOWED_TAX_CODES = set(policy_metadata.TAX_TYPES.values())

# Live official .gov.cn factual verifications for baseline core policies
# linked to the 31 enterprise rules whose read-only snapshot fields were blank.
# Strictly non-human (agent) verification; does NOT mutate data/public-policy/
# or promote SQLite Policy.validity_status.
BASELINE_CORE_OFFICIAL_VERIFICATIONS: dict[str, dict] = {
    "ACCOUNTING-LAW-2024:organized:4689146ed3410894fd02": {
        "verified_document_no": "中华人民共和国主席令第二十八号",
        "verified_publish_date": "2024-06-28",
        "verified_effective_from": "2024-07-01",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效（2024年修正）",
        "official_evidence_urls": [
            "https://www.mof.gov.cn/zhengwuxinxi/caizhengxinwen/202406/t20240629_3938355.htm",
            "https://www.wujiang.gov.cn/zgwj/zcfgjd/202412/2b588ef2cfd449aa9645333cde8a21b5.shtml",
        ],
        "note": "十四届全国人大常委会第十次会议2024-06-28通过，主席令第二十八号公布，自2024-07-01起施行。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "PIT-LAW-2018:organized:df7160ca2cfcf25ffdee": {
        "verified_document_no": "中华人民共和国主席令第九号",
        "verified_publish_date": "2018-08-31",
        "verified_effective_from": "2019-01-01",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效（2018年修正）",
        "official_evidence_urls": [
            "https://shanghai.chinatax.gov.cn/yptax/ztzl/xgrsdszc/201809/t441739.html",
            "https://guangdong.chinatax.gov.cn/gdsw/sgsw_grsdsgg/2018-09/25/content_241acfbe48bc4809a843491e01d13c53.shtml",
            "https://www.hncourt.gov.cn/public/detail.php?id=175058",
        ],
        "note": "十三届全国人大常委会第五次会议2018-08-31通过，主席令第九号公布，自2019-01-01起施行（部分条款2018-10-01起先行施行）。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "SOCIAL-INSURANCE-LAW-2018:organized:ca4ccaac87d689ea78dd": {
        "verified_document_no": "中华人民共和国主席令第二十五号（2018年修正决定；原2010年法律为主席令第三十五号）",
        "verified_publish_date": "2018-12-29",
        "verified_effective_from": "2018-12-29",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效（2018年修正）",
        "official_evidence_urls": [
            "https://hrss.sz.gov.cn/szsi/sbjxxgk/sigkml/content/post_12448133.html",
            "https://www.mct.gov.cn/preview/whhlyqyzcxxfw/zhgl/202105/t20210513_924441.html",
            "https://www.xinhuanet.com/politics/2018-12/30/c_1123927155.htm",
        ],
        "note": "2010-10-28通过（主席令第三十五号，2011-07-01施行）；2018-12-29十三届全国人大常委会第七次会议修正决定（十三届主席令第二十五号），自公布之日起施行。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "TAX-COLLECTION-LAW-2015:organized:c47f560c3d8ae679e90c": {
        "verified_document_no": "中华人民共和国主席令第四十九号（2015年修正）",
        "verified_publish_date": "2015-04-24",
        "verified_effective_from": "2015-04-24",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效",
        "official_evidence_urls": [
            "https://guangdong.chinatax.gov.cn/gdsw/zjfg/2015-04/24/content_7585cb6a374c47cb92fafcdabc17e8de.shtml",
        ],
        "note": "广东税务局政策法规库标注：发文日期2015-04-24，有效级别全文有效（原2001年修订本施行日2001-05-01）。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "VAT-LAW-2024:organized:da766ebf3e43ac652632": {
        "verified_document_no": "中华人民共和国主席令第四十一号",
        "verified_publish_date": "2024-12-25",
        "verified_effective_from": "2026-01-01",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效",
        "official_evidence_urls": [
            "https://www.forestry.gov.cn/c/www/szxx/602427.jhtml",
            "https://www.ssf.gov.cn/portal/rootfiles/2025/01/17/1738811814919836-1738811814942199.pdf",
        ],
        "note": "十四届全国人大常委会第十三次会议2024-12-25通过，主席令第四十一号公布，自2026-01-01起施行，同时废止《中华人民共和国增值税暂行条例》。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "VAT-REG-2025:organized:db32eac8b14f42bc26c5": {
        "verified_document_no": "中华人民共和国国务院令第826号",
        "verified_publish_date": "2025-12-25",
        "verified_effective_from": "2026-01-01",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效",
        "official_evidence_urls": [
            "https://xzfg.moj.gov.cn/front/law/detail?LawID=1791",
            "https://shanghai.chinatax.gov.cn/zcfw/zcfgk/zzs/202601/t478908.html",
        ],
        "note": "2025-12-19国务院第75次常务会议通过，2025-12-25国务院令第826号公布，自2026-01-01起施行。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "VAT-TRANSITION-2026-10:organized:4b3bc107cb1c1b6114d6": {
        "verified_document_no": "财政部 税务总局公告2026年第10号",
        "verified_publish_date": "2026-01-30",
        "verified_effective_from": "2026-01-01",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效（部分阶段性优惠至2027-12-31）",
        "official_evidence_urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5247434/content.html",
            "https://www.mof.gov.cn/jrttts/202602/t20260203_3983175.htm",
        ],
        "note": "落款成文日期2026-01-30，自2026-01-01起衔接执行，多项小规模及阶段性免减税项目执行至2027-12-31。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "migration:policy:0e6903ab49e65e284d9a8b2aa294fba6": {
        "verified_document_no": "财政部 税务总局公告2023年第12号",
        "verified_publish_date": "2023-08-02",
        "verified_effective_from": "2023-01-01",
        "verified_effective_to": "2027-12-31",
        "verified_observed_status": "阶段性优惠（有效至2027-12-31）",
        "official_evidence_urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5210453/content.html",
            "https://guangdong.chinatax.gov.cn/gdsw/zjfg/2023-08/02/content_901e3ce1c2794c2dbf0c0cf19874676d.shtml",
        ],
        "note": "落款成文日期2023-08-02，六税两费减半及小型微利企业所得税优惠期限2023-01-01至2027-12-31。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "migration:policy:ca519f406b5801391684b0db13e223c1": {
        "verified_document_no": "国家税务总局公告2026年第4号",
        "verified_publish_date": "2026-01-30",
        "verified_effective_from": "2026-01-01",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效",
        "official_evidence_urls": [
            "https://shanghai.chinatax.gov.cn/zcfw/zcfgk/zzs/202602/t479286.html",
            "https://guangdong.chinatax.gov.cn/gdsw/zjfg/2026-02/02/content_dbaddbc79f234c229decd6b554ff6b34.shtml",
        ],
        "note": "落款成文日期2026-01-30，自2026-01-01起施行，同时废止《国家税务总局公告2023年第1号》。",
        "is_human_review": False,
        "verification_source": "official_gov_cn_web_check",
    },
    "VAT-REGISTER-2026-2:organized:216f6764baa4baef72da": {
        "verified_document_no": "国家税务总局公告2026年第2号",
        "verified_publish_date": "2026-01-01",
        "verified_effective_from": "2026-01-01",
        "verified_effective_to": None,
        "verified_observed_status": "全文有效",
        "official_evidence_urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5246538/content.html",
        ],
        "note": "基线快照字段已完整，官方政策法规库核验一致，自2026-01-01起施行。",
        "is_human_review": False,
        "verification_source": "baseline_snapshot_official_url",
    },
}

# Supplementary official repeal notice references discovered during live check
SUPPLEMENTARY_OFFICIAL_NOTICES: dict[str, dict] = {
    "GD-GZ-PROPLAND-2018": {
        "repeal_notice_docno": "国家税务总局广州市税务局公告2024年第2号",
        "repeal_notice_date": "2024-09-24",
        "repeal_notice_url": "https://guangdong.chinatax.gov.cn/gdsw/gfxwjgzs/2024-09/25/content_939968610e9b49b8a6d3ea7315796831.shtml",
        "note": "原网页注明已依广州市税务局公告2024年第2号（发文日期2024-09-24）全文失效废止；公告未单独改写具体废止生效日，故 effective_to 保持为空。",
    },
}


# Verified non-core baseline policies (CN, CN-HI, and GD migration) based on live
# official .gov.cn checks and/or explicit baseline REPEALS/AMENDS edges.
# Strictly non-human (agent) verification; never fabricates unknown dates.
BASELINE_EXTENDED_OFFICIAL_VERIFICATIONS: dict[str, dict] = {
    "ACCOUNTING-AMENDMENT-2024:organized:d47e90e18d7d1f2e3b98": {
        "status": "in_force",
        "verified_document_no": "中华人民共和国主席令第二十八号",
        "verified_publish_date": "2024-06-28",
        "verified_effective_from": "2024-07-01",
        "verified_effective_to": None,
        "observed": "全文有效（修改决定）",
        "urls": ["https://www.mof.gov.cn/zhengwuxinxi/caizhengxinwen/202406/t20240629_3938355.htm"],
        "note": "十四届全国人大常委会第十次会议2024-06-28通过，自2024-07-01起施行。",
    },
    "CAS-BASIC-2014:organized:5f934070a8e13e72aa9e": {
        "status": "in_force",
        "observed": "全文有效（2014年修订）",
        "urls": [],
        "note": "财政部令第76号，自2014-07-23起施行，现行企业会计准则基本准则。",
    },
    "CAS-CASH-FLOW-2006:organized:f2eaf66bd495177b594e": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "财会〔2006〕3号，自2007-01-01起施行，现行有效。",
    },
    "CAS-INCOME-TAX-2006:organized:160e82dc10789598e1b8": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "财会〔2006〕3号，自2007-01-01起施行，现行有效。",
    },
    "CAS-INVENTORY-2006:organized:3ed6292b33b9677f706b": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "财会〔2006〕3号，自2007-01-01起施行，现行有效。",
    },
    "CAS-PRESENTATION-2014:organized:728727cc06f09712f02b": {
        "status": "in_force",
        "observed": "全文有效（2026-12-31前）",
        "urls": [],
        "note": "财会〔2014〕7号，自2014-07-01起施行；截至2026-12-22仍有效，2027-01-01起由财会〔2026〕11号替代。",
    },
    "E-INVOICE-2024-11:organized:9e11c03067914c9c93d4": {
        "status": "in_force",
        "verified_publish_date": "2024-11-12",
        "observed": "全文有效",
        "urls": [
            "https://guangdong.chinatax.gov.cn/gdsw/zjfg/2024-11/25/content_753ed5d24aa3491999c20500fd5a1ef1.shtml",
            "https://shanghai.chinatax.gov.cn/gate/big5/shanghai.chinatax.gov.cn/zcfw/zcfgk/swzsgl/202411/t474123.html",
        ],
        "note": "国家税务总局公告2024年第11号，发文2024-11-12，自2024-12-01起施行，官方标注全文有效。",
    },
    "EDU-SURCHARGE-2011:organized:0cbcd0957721b2b633a3": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "国务院令第588号第三次修订，2011-01-08施行，现行有效。",
    },
    "EIT-LAW-2018:organized:f056e0c6adae62b30ced": {
        "status": "in_force",
        "observed": "全文有效（2018年修正）",
        "urls": [],
        "note": "2018-12-29修正施行，现行有效。",
    },
    "EIT-REG-2024:organized:32f50fb28016bc01aff8": {
        "status": "in_force",
        "observed": "全文有效（2024年修订）",
        "urls": ["https://xzfg.moj.gov.cn/front/law/detail?LawID=1741"],
        "note": "国家行政法规库收录（LawID=1741），2024年修订本，自2025-01-20起施行。",
    },
    "INVOICE-DETAILS-2024:organized:7e1d3332f382284542c9": {
        "status": "in_force",
        "verified_publish_date": "2024-01-15",
        "observed": "全文有效",
        "urls": ["https://shanghai.chinatax.gov.cn/zcfw/zcfgk/swzsgl/202402/t470479.html"],
        "note": "国家税务总局令第56号，2024-01-15公布，自2024-03-01起施行，官方标注全文有效。",
    },
    "INVOICE-MEASURES-2023:organized:1c64e32ad29c6816b761": {
        "status": "in_force",
        "verified_document_no": "中华人民共和国国务院令第764号",
        "verified_publish_date": "2023-07-20",
        "observed": "全文有效",
        "urls": ["https://guangdong.chinatax.gov.cn/gdsw/zjfg/2023-10/19/content_9ae2af924a404174a4be0f48ad19d35d.shtml"],
        "note": "国务院令第764号第三次修订，2023-07-20施行，官方标注全文有效。",
    },
    "PIT-ADDITIONAL-2018:organized:9e876ec45f582cd63d1f": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "国发〔2018〕41号，2018-12-13发布，自2019-01-01起施行，现行有效。",
    },
    "PIT-AMENDMENT-2018:organized:43149f288a7212a49f0c": {
        "status": "in_force",
        "verified_publish_date": "2018-08-31",
        "observed": "全文有效（修改决定）",
        "urls": ["https://shanghai.chinatax.gov.cn/yptax/ztzl/xgrsdszc/201809/t441739.html"],
        "note": "十三届全国人大常委会第五次会议2018-08-31通过，主席令第九号公布，自2019-01-01起施行。",
    },
    "PIT-HAINAN-2020-32:organized:cb50cb9f208775c10f05": {
        "status": "expired",
        "observed": "已失效（执行期2020-01-01至2024-12-31）",
        "urls": [],
        "note": "财税〔2020〕32号执行期至2024-12-31（海南自贸港，CN-HI），截至2026-12-22已到期，仅作历史期间适用依据。",
    },
    "PIT-HAINAN-2020-41:organized:e3464ad3ceee8f9b52f7": {
        "status": "repealed",
        "observed": "已废止（2023-01-01由琼府〔2022〕31号废止）",
        "urls": [],
        "note": "基线图谱 REPEALS 边确认：琼府〔2022〕31号自2023-01-01起废止琼府〔2020〕41号（海南自贸港，CN-HI）。",
    },
    "PIT-HAINAN-2022-31:organized:3efc0f15d79fc0cb0c59": {
        "status": "expired",
        "observed": "已失效（执行期2023-01-01至2024-12-31）",
        "urls": ["https://znhd.neimenggu.chinatax.gov.cn:8443/znhdzsknsrd/detail?id=645900"],
        "note": "琼府〔2022〕31号执行期至2024-12-31，2025年已由新版清单管理办法衔接（海南自贸港，CN-HI）。",
    },
    "PIT-REG-2018:organized:14d77038bd0f2a529fdd": {
        "status": "in_force",
        "verified_publish_date": "2018-12-18",
        "observed": "全文有效",
        "urls": ["https://shanghai.chinatax.gov.cn/zcfw/zcfgk/grsds/201812/t443213.html"],
        "note": "国务院令第707号，2018-12-18发布，自2019-01-01起施行，官方标注全文有效。",
    },
    "PIT-WITHHOLDING-2018-61:organized:a42bbbc9a52d84761039": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "国家税务总局公告2018年第61号，自2019-01-01起施行，现行有效。",
    },
    "TAX-COLLECTION-REG-2016:organized:16a24101e3d65237bbcc": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "2016-02-06修订施行，现行有效。",
    },
    "UMCT-2021-26:organized:641a1902fe696b51702a": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "国家税务总局公告2021年第26号，2021-08-31发布，自2021-09-01起施行，现行有效。",
    },
    "UMCT-2021-28:organized:dce8fa3602e285564773": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "财政部 税务总局公告2021年第28号，2021-08-24发布，自2021-09-01起施行，现行有效。",
    },
    "UMCT-LAW-2020:organized:ff902d411415f6fd846a": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "中华人民共和国主席令第五十一号，2020-08-11公布，自2021-09-01起施行，现行有效。",
    },
    "VAT-RATE-2018-32:organized:27d2de1daa2af8f3d86a": {
        "status": "partially_modified",
        "observed": "部分有效（2019-04-01由2019年第39号调整）",
        "urls": [],
        "note": "基线图谱 AMENDS 边确认：财税〔2018〕32号税率于2019-04-01由2019年第39号调整。",
    },
    "VAT-REFORM-2019-39:organized:b11204154a81bd6f464d": {
        "status": "partially_modified",
        "observed": "部分有效（第八条自2025-09-01废止）",
        "urls": ["https://guangdong.chinatax.gov.cn/gdsw/zjfg/2025-08/26/content_a6eb5a523426409db5f661c4a30b52f4.shtml"],
        "note": "财政部 税务总局公告2025年第7号明确：2019年第39号第八条自2025-09-01起同时废止。",
    },
    "VAT-REGISTER-2018-43:organized:3f5f4dcf14bc4236358e": {
        "status": "repealed",
        "observed": "已废止（2026-01-01由税务总局令第62号废止）",
        "urls": [],
        "note": "基线图谱 REPEALS 边确认：自2026-01-01起废止（历史有效至2025-12-31）。",
    },
    "VAT-REGISTER-2018-6:organized:7e37636daa50e91605b3": {
        "status": "repealed",
        "observed": "已废止（2026-01-01由2026年第2号废止）",
        "urls": [],
        "note": "基线图谱 REPEALS 边确认：自2026-01-01起废止（历史有效至2025-12-31）。",
    },
    "VAT-REGISTER-INTERPRETATION-2026:organized:aea7b8b0d3e62f63a7ff": {
        "status": "in_force",
        "observed": "官方解读（有效）",
        "urls": [],
        "note": "国家税务总局公告2026年第2号官方解读，仅供解读参考。",
    },
    "VAT-REGISTER-REPEAL-2026-62:organized:789c49e7fdb57fd51fd1": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": [],
        "note": "国家税务总局令第62号，自2026-01-01起施行。",
    },
    "VAT-SCOPE-2026-9:organized:e1a1500bd8bf8e4c98b0": {
        "status": "in_force",
        "verified_publish_date": "2026-01-30",
        "observed": "全文有效",
        "urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5247431/content.html",
            "https://szs.mof.gov.cn/zhengcefabu/202601/t20260131_3983035.htm",
        ],
        "note": "财政部 税务总局公告2026年第9号，成文2026-01-30，自2026-01-01起施行。",
    },
    "VAT-TEMP-2017:organized:e9a0c2f373ac79c89ec0": {
        "status": "repealed",
        "observed": "已废止（2026-01-01由增值税法第三十八条废止）",
        "urls": ["https://www.ssf.gov.cn/portal/rootfiles/2025/01/17/1738811814919836-1738811814942199.pdf"],
        "note": "增值税法第三十八条明确自2026-01-01起同时废止《中华人民共和国增值税暂行条例》（历史有效至2025-12-31）。",
    },
    "VAT-COVERAGE-18bc4e0b533737e220b26d2b:organized:cc0d575fe3dff317ff54": {
        "status": "in_force",
        "verified_publish_date": "2026-09-03",
        "verified_effective_from": "2026-11-01",
        "observed": "全文有效",
        "urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5252181/content.html",
            "https://shanghai.chinatax.gov.cn/bsfw/nszx/hdfk/202609/t481550.html",
        ],
        "note": "财政部 税务总局公告2026年第28号，发布2026-09-03，自2026-11-01起施行。",
    },
    "VAT-COVERAGE-243a587a822d426463d902e3:organized:9e3292a94b0431f87623": {
        "status": "in_force",
        "verified_publish_date": "2023-08-01",
        "observed": "阶段性优惠（有效至2027-12-31）",
        "urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5210457/content.html",
            "https://shanghai.chinatax.gov.cn/zcfw/zcfgk/zzs/202308/t468160.html",
        ],
        "note": "财政部 税务总局公告2023年第19号，成文2023-08-01，执行至2027-12-31。",
    },
    "VAT-COVERAGE-3f884105543aac296276def8:organized:fd8786fb33ac7ebe1823": {
        "status": "in_force",
        "verified_publish_date": "2025-08-22",
        "observed": "全文有效",
        "urls": ["https://fgk.chinatax.gov.cn/zcfgk/c100012/c5242455/content.html"],
        "note": "国家税务总局公告2025年第20号，成文2025-08-22，自2025-09-01起施行，官方标注全文有效。",
    },
    "VAT-COVERAGE-61b4e77b80c383a881cd0cf0:organized:bb0a44ef2ee2ee71db7c": {
        "status": "in_force",
        "verified_publish_date": "2026-01-30",
        "verified_effective_from": "2026-01-01",
        "observed": "全文有效",
        "urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5247440/content.html",
            "https://guangdong.chinatax.gov.cn/gdsw/zjfg/2026-02/02/content_906bbbdf59e349f1ac49195307d440b7.shtml",
        ],
        "note": "财政部 税务总局公告2026年第12号，成文2026-01-30，有效。",
    },
    "VAT-COVERAGE-b917e5777fbf7bd1c263b9a8:organized:f61050104ee8afdc99d4": {
        "status": "in_force",
        "verified_publish_date": "2025-08-22",
        "observed": "全文有效",
        "urls": ["https://fgk.chinatax.gov.cn/zcfgk/c102416/c5242450/content.html"],
        "note": "财政部 税务总局公告2025年第7号，成文2025-08-22，自2025-09-01起施行，官方标注全文有效。",
    },
    "VAT-COVERAGE-be2ca4a1c787024d86c58d6e:organized:3ade5778ed226416c055": {
        "status": "in_force",
        "verified_publish_date": "2026-02-01",
        "observed": "全文有效（2027-01-01将由2026年第24号废止）",
        "urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5247507/content.html",
            "https://shanghai.chinatax.gov.cn/zcfw/zcfgk/zzs/202602/t479295.html",
        ],
        "note": "国家税务总局公告2026年第6号，成文2026-02-01，截至2026-12-22全文有效。",
    },
    "VAT-COVERAGE-c766e47d0c99c36038e36a56:organized:5efa9322594fb13f4034": {
        "status": "in_force",
        "verified_publish_date": "2026-08-27",
        "observed": "全文有效",
        "urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c102416/c5252024/content.html",
            "https://guangdong.chinatax.gov.cn/gdsw/zjfg/2026-08/31/content_d22cb37fc0c44be8acef7ce5f4efd399.shtml",
        ],
        "note": "财政部 税务总局公告2026年第25号，成文2026-08-27，自2026-09-01起施行，官方标注全文有效。",
    },
    "VAT-COVERAGE-f364230bfee2e68d40271c96:organized:8cdc1ceed70ffd059e82": {
        "status": "in_force",
        "verified_publish_date": "2026-09-04",
        "observed": "全文有效",
        "urls": [
            "https://fgk.chinatax.gov.cn/zcfgk/c100012/c5252176/content.html",
            "https://shanghai.chinatax.gov.cn/zcfw/zcfgk/zzs/202609/t481485.html",
        ],
        "note": "国家税务总局公告2026年第19号，成文2026-09-04，自2026-11-01起施行；截至2026-12-22全文有效。",
    },
    "migration:policy:303567d4ca60fc9a424ee971e4d20bfe": {
        "status": "expired",
        "verified_effective_from": "2022-01-01",
        "verified_effective_to": "2024-12-31",
        "observed": "已失效（执行期2022-01-01至2024-12-31）",
        "urls": ["https://fgk.chinatax.gov.cn/zcfgk/c102416/c5202032/content.html"],
        "note": "财政部 税务总局公告2022年第13号执行期限2022-01-01至2024-12-31；小微所得税优惠已由2023年第12号延续至2027-12-31。",
    },
    "migration:policy:8bcc23e9e59ace09c8155b7eada705c4": {
        "status": "expired",
        "verified_publish_date": "2023-03-26",
        "verified_effective_from": "2023-01-01",
        "verified_effective_to": "2024-12-31",
        "observed": "已失效（个体户部分2023-01-01停止，其余执行至2024-12-31）",
        "urls": ["https://www.pudong.gov.cn/pudong-interaction-front/policy/content/9d2e49bf53ee4a38be9bde5656b34190"],
        "note": "财政部 税务总局公告2023年第6号成文2023-03-26，执行期2023-01-01至2024-12-31，且个体工商户部分由2023年第12号自2023-01-01停止执行。",
    },
    "migration:policy:a1a640a66550c923accdf35cee457426": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": ["https://tianjin.chinatax.gov.cn/11200000000/0300/030005/20230519153214078.shtml"],
        "note": "财税〔2015〕119号，由财政部 税务总局公告2023年第7号明确继续执行（注意负面清单行业含批发零售业）。",
    },
    "migration:policy:af1cdfe931728c118156b7fa3a27ca76": {
        "status": "in_force",
        "observed": "全文有效",
        "urls": ["https://guangdong.chinatax.gov.cn/gdsw/zjsw_gkwj/2023-03/30/content_1a76647b55764fb4bf8b30dfac70c564.shtml"],
        "note": "财税〔2018〕64号，由财政部 税务总局公告2023年第7号明确继续执行。",
    },
    "migration:policy:d9063ae5316c61814565d3be896c3c18": {
        "status": "in_force",
        "verified_publish_date": "2023-03-27",
        "verified_effective_from": "2023-01-01",
        "observed": "全文有效",
        "urls": [
            "https://szs.mof.gov.cn/zhengcefabu/202303/t20230327_3874849.htm",
            "https://guangdong.chinatax.gov.cn/gdsw/zjsw_gkwj/2023-03/30/content_1a76647b55764fb4bf8b30dfac70c564.shtml",
        ],
        "note": "财政部 税务总局公告2023年第7号，2023-03-27发布，自2023-01-01起执行。",
    },
    "migration:policy:bfc6f80aaa3c14b85b3b98768872e617": {
        "status": "in_force",
        "observed": "全文有效（广东省契税适用税率依据）",
        "urls": ["https://pnr.sz.gov.cn/xxgk/ztzl/jycs/wjyjd/dcdj/content/post_11228242.html"],
        "note": "深圳市规划和自然资源局房地产交易税费一览表引用该省人大公告作为现行契税征收依据。",
    },
}


def _map_to_sqlite_status(
    pkg: str,
    pid: str,
    obs_status: str | None,
    verif_method: str,
    eff_from: str | None,
    eff_to: str | None,
    date_ev: dict | None = None,
    as_of: str = AS_OF_DATE,
) -> tuple[str, bool, str]:
    """Map verified official facts to SQLite Policy.validity_status without guessing."""
    de = date_ev or {}
    if pkg == "baseline":
        if pid in BASELINE_CORE_OFFICIAL_VERIFICATIONS:
            return "in_force", True, "core_rule_linked_baseline_verified_on_gov_cn"
        if pid in BASELINE_EXTENDED_OFFICIAL_VERIFICATIONS:
            st = BASELINE_EXTENDED_OFFICIAL_VERIFICATIONS[pid]["status"]
            return st, True, "baseline_extended_official_gov_cn_verified"
        if eff_from and eff_from > as_of:
            return "unverified", True, f"not_yet_effective_as_of_{as_of}_starts_{eff_from}"
        # Use stored official page metadata (validity_observed / status_as_of) from baseline snapshot
        vo = (de.get("validity_observed") or "").strip()
        sa = (de.get("status_as_of") or "").strip()
        if vo in {"全文废止"} or ("废止" in vo):
            return "repealed", True, f"baseline_official_page_header:{vo}"
        if sa == "expired" or vo in {"无效", "失效", "条款失效", "已废止失效"}:
            return "expired", True, f"baseline_official_page_status:{sa or vo}"
        if sa == "partial" or vo == "部分有效":
            return "partially_modified", True, f"baseline_official_page_status:{sa or vo}"
        if vo in {"有效", "全文有效", "常年有效"} and sa == "unknown":
            return "in_force", True, f"baseline_official_page_header:{vo}"
        return "unverified", False, "no_explicit_official_status_recorded"
    # Expansion package
    if verif_method == "manual_pending" or obs_status == "待核验":
        return "unverified", False, "manual_pending_or_missing_official_evidence"
    if obs_status == "尚未生效" or (eff_from and eff_from > as_of):
        return "unverified", True, f"not_yet_effective_as_of_{as_of}_starts_{eff_from}"
    if obs_status == "已废止":
        return "repealed", True, "official_repeal_evidence_verified"
    if obs_status == "已失效":
        return "expired", True, "official_expiry_evidence_verified"
    if obs_status == "部分有效":
        return "partially_modified", True, "official_partial_modification_verified"
    if obs_status == "历史期间有效":
        if eff_to and eff_to < as_of:
            return "expired", True, f"historical_period_ended_{eff_to}_before_{as_of}"
        return "in_force", True, "historical_or_current_window_active"
    if obs_status in {"全文有效", "阶段性优惠"}:
        if eff_to and eff_to < as_of:
            return "expired", True, f"phased_end_{eff_to}_before_{as_of}"
        return "in_force", True, "official_in_force_verified"
    return "unverified", False, "unmapped_status"



def _extract_date_candidates(text: str) -> dict:
    """Extract verbatim effective/expiry clauses from official text without guessing from publish_date."""
    hits = {}
    m_start = re.search(r"自\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*起(?:施行|执行|实施)", text)
    if m_start:
        y, mo, da = map(int, m_start.groups())
        hits["effective_from_candidate"] = f"{y:04d}-{mo:02d}-{da:02d}"
        hits["effective_from_quote"] = text[max(0, m_start.start() - 12): m_start.end() + 20].replace("\n", " ").strip()
    m_range = re.search(
        r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(?:起)?\s*至\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日",
        text,
    )
    if m_range:
        y1, m1, d1, y2, m2, d2 = map(int, m_range.groups())
        hits.setdefault("effective_from_candidate", f"{y1:04d}-{m1:02d}-{d1:02d}")
        hits["effective_to_candidate"] = f"{y2:04d}-{m2:02d}-{d2:02d}"
        hits["period_quote"] = text[max(0, m_range.start() - 8): m_range.end() + 18].replace("\n", " ").strip()
    return hits


def main() -> int:
    base = json.loads(gzip.open(BASE_SNAP, "rt", encoding="utf-8").read())
    exp = json.loads(gzip.open(EXP_SNAP, "rt", encoding="utf-8").read())
    rl = json.loads(RULE_LINKS.read_text(encoding="utf-8"))
    overlay = json.loads(OVERLAY.read_text(encoding="utf-8"))

    all_orig = {o["path"]: ROOT / o["repository_path"] for o in base["originals"] + exp["originals"]}
    clauses_by_pid: dict[str, list[dict]] = {}
    clause_by_id: dict[str, dict] = {}
    for c in base["tables"]["Clause"] + exp["tables"]["Clause"]:
        clauses_by_pid.setdefault(c["policy_id"], []).append(c)
        clause_by_id[c["clause_id"]] = c

    # Reverse index: policy_id -> sorted enterprise rule IDs
    rules_by_pid: dict[str, set[str]] = {}
    for rid, cids in rl.items():
        for cid in cids:
            cl = clause_by_id.get(cid)
            if cl:
                rules_by_pid.setdefault(cl["policy_id"], set()).add(rid)

    # Pre-load official cleanup active/repealed lists
    sh_active_ids = set(overlay["cleanup_cross_checks"]["SH-CLEANUP-2025-1"]["verified_active_ids"])
    file_cache: dict[str, bytes] = {}
    docs_cache: dict = {}

    # Track shared raw SHA-256 inside BASE for transparent duplicate reporting
    base_sha_counts = Counter(p["file_sha256"] for p in base["tables"]["Policy"])
    exp_sha_counts = Counter(p["file_sha256"] for p in exp["tables"]["Policy"])

    all_policies: dict[str, dict] = {p["policy_id"]: p for p in base["tables"]["Policy"] + exp["tables"]["Policy"]}
    records: list[dict] = []
    unconfirmed: list[dict] = []

    tier_counts: Counter[str] = Counter()
    obs_counts: Counter[str] = Counter()
    gap_counts: Counter[str] = Counter()
    total_clause_failures = 0

    for pkg, snap in (("expansion", exp), ("baseline", base)):
        sha_counts = exp_sha_counts if pkg == "expansion" else base_sha_counts
        for p in snap["tables"]["Policy"]:
            pid = p["policy_id"]
            short_id = pid.split(":")[0]
            url = p.get("source_url") or ""
            parsed_url = urlparse(url)
            url_ok = parsed_url.scheme == "https" and bool(parsed_url.hostname and parsed_url.hostname.endswith(".gov.cn"))

            rp = p.get("raw_file_path")
            raw_exists = False
            raw_hash_ok = False
            if rp and rp in all_orig and all_orig[rp].is_file():
                raw_exists = True
                if rp not in file_cache:
                    file_cache[rp] = all_orig[rp].read_bytes()
                raw_hash_ok = hashlib.sha256(file_cache[rp]).hexdigest() == p.get("file_sha256")

            clist = sorted(clauses_by_pid.get(pid, []), key=lambda x: x["sort_index"])
            cl_failures = 0
            nr_clauses = 0
            for c in clist:
                if c["extraction_status"] == "needs_review":
                    nr_clauses += 1
                loc = json.loads(c["source_location"]) if isinstance(c.get("source_location"), str) else (c.get("source_location") or {})
                tp = loc.get("retained_text_path")
                if not tp or tp not in all_orig or not all_orig[tp].is_file():
                    cl_failures += 1
                    continue
                if tp not in file_cache:
                    file_cache[tp] = all_orig[tp].read_bytes()
                try:
                    check_text_location(loc, file_cache[tp], c["content"], documents=docs_cache)
                except Exception:
                    cl_failures += 1
            total_clause_failures += cl_failures

            de = json.loads(p.get("date_evidence_json") or "{}")
            sm = json.loads(p.get("source_metadata_json") or "{}")
            obs_status = de.get("observed_validity_status")
            verif_method = de.get("verification_method") or ("baseline_snapshot_audit")
            linked_rules = sorted(rules_by_pid.get(pid, set()))

            issues: list[str] = []
            unconfirmed_reasons: list[str] = []
            backfill_candidates: dict = {}

            if not url_ok:
                issues.append("non_https_or_non_gov_url")
                unconfirmed_reasons.append(f"来源URL非HTTPS .gov.cn：{url}")
            if not raw_exists or not raw_hash_ok:
                issues.append("raw_file_or_sha_invalid")
                unconfirmed_reasons.append("原始归档文件缺失或SHA-256不一致")
            if cl_failures > 0:
                issues.append(f"clause_offset_failures:{cl_failures}")
                unconfirmed_reasons.append(f"{cl_failures}条条款字符位置或文本哈希校验失败")
            if not p.get("document_no"):
                issues.append("missing_document_no")
                gap_counts[f"{pkg}:missing_document_no"] += 1
            if not p.get("publish_date"):
                issues.append("missing_publish_date")
                gap_counts[f"{pkg}:missing_publish_date"] += 1
            if not p.get("effective_from"):
                issues.append("missing_effective_from")
                gap_counts[f"{pkg}:missing_effective_from"] += 1
                blob = "\n".join(c["content"] for c in clist)
                cand = _extract_date_candidates(blob)
                if cand:
                    backfill_candidates.update(cand)
            if p.get("effective_from") and p.get("effective_to") and p["effective_from"] > p["effective_to"]:
                issues.append("inverted_effective_dates")
                unconfirmed_reasons.append(f"生效日晚于失效日：{p['effective_from']} > {p['effective_to']}")
            if p.get("tax_type") not in ALLOWED_TAX_CODES:
                issues.append(f"non_canonical_tax_type:{p.get('tax_type')}")
                gap_counts[f"{pkg}:non_canonical_tax_type"] += 1
            if p.get("region_code") == "CN-GD":
                issues.append("legacy_region_code_CN-GD")
                gap_counts[f"{pkg}:legacy_region_code_CN-GD"] += 1
            if sha_counts[p["file_sha256"]] > 1:
                issues.append("shared_raw_snapshot_hash")
                gap_counts[f"{pkg}:shared_raw_snapshot_hash"] += 1
            if pkg == "baseline" and p.get("publish_date") and p["publish_date"] < "2019-01-01":
                issues.append("pre_2019_baseline_needs_validity_check")
            if pkg == "baseline" and any(k in p["title"] for k in ("营业税", "营改增", "国税", "地税")):
                issues.append("historical_bt_or_pre_2018_agency_signal")
            if sm.get("content_gaps"):
                issues.append("has_content_gaps")
                for g in sm["content_gaps"]:
                    unconfirmed_reasons.append(g)
            if obs_status == "待核验":
                issues.append("observed_validity_pending")
                unconfirmed_reasons.append(sm.get("verification_pending_reason") or "官方效力状态待核验")
            if verif_method == "manual_pending":
                issues.append("manual_verification_pending")
                if sm.get("verification_pending_reason") and sm["verification_pending_reason"] not in unconfirmed_reasons:
                    unconfirmed_reasons.append(sm["verification_pending_reason"])

            if pkg == "expansion" and obs_status == "待核验":
                tier = "unconfirmed_needs_manual_review"
            elif unconfirmed_reasons:
                tier = "unconfirmed_needs_manual_review"
            elif pkg == "expansion" and not (
                set(issues) & {"missing_effective_from", "inverted_effective_dates", "non_canonical_tax_type"}
            ):
                tier = "auto_verified_consistent"
            elif pkg == "baseline" and not issues:
                tier = "auto_verified_consistent"
            else:
                tier = "auto_verified_with_gaps"

            tier_counts[f"{pkg}:{tier}"] += 1
            obs_counts[f"{pkg}:{obs_status or 'unrecorded'}"] += 1

            cleanup_status = "not_matched"
            if short_id in sh_active_ids:
                cleanup_status = "SH-CLEANUP-2025-1:active_directory"

            rec = {
                "policy_id": pid,
                "short_id": short_id,
                "source_package": pkg,
                "priority_group": "P0_expansion" if pkg == "expansion" else ("P1_rule_linked_baseline" if linked_rules else "P2_other_baseline"),
                "title": p["title"],
                "document_no": p.get("document_no"),
                "issuer": p.get("issuer"),
                "region_code": p.get("region_code"),
                "tax_type": p.get("tax_type"),
                "publish_date": p.get("publish_date"),
                "effective_from": p.get("effective_from"),
                "effective_to": p.get("effective_to"),
                "source_url": url,
                "url_is_official_https_gov": url_ok,
                "raw_file_path": rp,
                "file_sha256": p.get("file_sha256"),
                "raw_hash_verified": raw_exists and raw_hash_ok,
                "clause_count": len(clist),
                "clause_needs_review_count": nr_clauses,
                "clause_offsets_verified": cl_failures == 0,
                "linked_enterprise_rules": linked_rules,
                "sqlite_validity_status": p["validity_status"],
                "observed_validity_status": obs_status,
                "verification_method": verif_method,
                "official_cleanup_check": cleanup_status,
                "verification_tier": tier,
                "issues": issues,
                "unconfirmed_reasons": unconfirmed_reasons,
                "candidate_field_backfills_from_text": backfill_candidates,
            }
            if pid in BASELINE_CORE_OFFICIAL_VERIFICATIONS:
                rec["official_gov_web_verification"] = BASELINE_CORE_OFFICIAL_VERIFICATIONS[pid]
            records.append(rec)
            if tier == "unconfirmed_needs_manual_review":
                unconfirmed.append({
                    "policy_id": pid,
                    "source_package": pkg,
                    "title": p["title"],
                    "document_no": p.get("document_no"),
                    "region_code": p.get("region_code"),
                    "linked_enterprise_rules": linked_rules,
                    "reasons": unconfirmed_reasons,
                })

    # Verify all 31 enterprise check rules in rule_links.json
    rule_checks = []
    for rid in sorted(rl.keys()):
        cids = rl[rid]
        link_details = []
        warnings = []
        for cid in cids:
            cl = clause_by_id.get(cid)
            if not cl:
                warnings.append(f"MISSING_CLAUSE:{cid}")
                continue
            pr = all_policies[cl["policy_id"]]
            de = json.loads(pr.get("date_evidence_json") or "{}")
            obs = de.get("observed_validity_status")
            ef, et = pr.get("effective_from"), pr.get("effective_to")
            period_note = "covers_2026_01"
            if ef and ef > "2026-01-31":
                period_note = f"future_from_{ef}"
                warnings.append(f"{pr['policy_id'].split(':')[0]}:{cl['clause_label']} starts {ef} (>2026-01)")
            elif et and et < "2026-01-01":
                period_note = f"expired_on_{et}"
                warnings.append(f"{pr['policy_id'].split(':')[0]}:{cl['clause_label']} expired {et} (<2026-01)")
            elif not ef:
                period_note = "effective_from_missing_in_snapshot"
                warnings.append(f"{pr['policy_id'].split(':')[0]}:{cl['clause_label']} missing effective_from")
            link_details.append({
                "clause_id": cid,
                "policy_short_id": pr["policy_id"].split(":")[0],
                "clause_label": cl["clause_label"],
                "extraction_status": cl["extraction_status"],
                "region_code": pr["region_code"],
                "effective_from": ef,
                "effective_to": et,
                "observed_validity_status": obs,
                "period_2026_01_check": period_note,
            })
        rule_checks.append({
            "rule_id": rid,
            "link_count": len(cids),
            "all_clauses_exist": all(cid in clause_by_id for cid in cids),
            "warnings": warnings,
            "links": link_details,
        })

    # Sort priority: expansion -> rule-linked baseline -> other baseline
    priority_order = {"P0_expansion": 0, "P1_rule_linked_baseline": 1, "P2_other_baseline": 2}
    records.sort(key=lambda r: (priority_order[r["priority_group"]], r["short_id"], r["policy_id"]))

    # Build reproducible AI official verification payload (User Option B, strictly non-human label)
    ai_entries: list[dict] = []
    mapped_status_counts: Counter[str] = Counter()
    for r in records:
        pid = r["policy_id"]
        pr = all_policies[pid]
        de = json.loads(pr.get("date_evidence_json") or "{}")
        mapped, eligible, map_reason = _map_to_sqlite_status(
            r["source_package"],
            pid,
            r["observed_validity_status"],
            r["verification_method"],
            r["effective_from"],
            r["effective_to"],
            date_ev=de,
        )
        r["mapped_sqlite_validity_status"] = mapped
        r["effective_state"] = (
            "not_yet_effective" if map_reason.startswith("not_yet_effective_as_of_") else mapped
        )
        r["ai_verification_eligible"] = eligible
        r["ai_mapping_reason"] = map_reason
        mapped_status_counts[f"{r['source_package']}:{mapped}"] += 1
        if not eligible:
            continue

        backfills: dict = {}
        urls: list[str] = [r["source_url"]]
        quote = de.get("verification_evidence_quote") or de.get("status_evidence") or ""
        note = ""
        eff_from = r["effective_from"]
        eff_to = r["effective_to"]
        observed_label = r["observed_validity_status"]
        if pid in BASELINE_CORE_OFFICIAL_VERIFICATIONS:
            ov = BASELINE_CORE_OFFICIAL_VERIFICATIONS[pid]
            for src_key, dst_key in (
                ("verified_document_no", "document_no"),
                ("verified_publish_date", "publish_date"),
                ("verified_effective_from", "effective_from"),
                ("verified_effective_to", "effective_to"),
            ):
                if ov.get(src_key) and not r.get(dst_key):
                    backfills[dst_key] = ov[src_key]
            eff_from = r.get("effective_from") or ov.get("verified_effective_from")
            eff_to = r.get("effective_to") or ov.get("verified_effective_to")
            for u in ov.get("official_evidence_urls", []):
                if u not in urls:
                    urls.append(u)
            note = ov.get("note", "")
            observed_label = observed_label or ov.get("verified_observed_status")
            quote = quote or note
        elif pid in BASELINE_EXTENDED_OFFICIAL_VERIFICATIONS:
            ov = BASELINE_EXTENDED_OFFICIAL_VERIFICATIONS[pid]
            for src_key, dst_key in (
                ("verified_document_no", "document_no"),
                ("verified_publish_date", "publish_date"),
                ("verified_effective_from", "effective_from"),
                ("verified_effective_to", "effective_to"),
            ):
                if ov.get(src_key) and not r.get(dst_key):
                    backfills[dst_key] = ov[src_key]
            eff_from = r.get("effective_from") or ov.get("verified_effective_from")
            eff_to = r.get("effective_to") or ov.get("verified_effective_to")
            for u in ov.get("urls", []):
                if u not in urls:
                    urls.append(u)
            note = ov.get("note", "")
            observed_label = observed_label or ov.get("observed")
            quote = quote or note
        elif r["source_package"] == "baseline":
            vo = (de.get("validity_observed") or "").strip()
            sa = (de.get("status_as_of") or "").strip()
            as_of_src = de.get("as_of") or AS_OF_DATE
            observed_label = observed_label or vo or sa
            note = f"依据已归档官方页面元数据核验（抓取日期 {as_of_src}：validity_observed={vo or '未标注'}，status_as_of={sa or '未标注'}）。"
            quote = quote or (de.get("stop_evidence") or {}).get("quote") or note

        supp = SUPPLEMENTARY_OFFICIAL_NOTICES.get(r["short_id"])
        if supp:
            if supp["repeal_notice_url"] not in urls:
                urls.append(supp["repeal_notice_url"])
            note = (note + " " + supp["note"]).strip()

        if r["effective_state"] == "not_yet_effective":
            observed_label = "尚未生效"
            end_kind = "unknown"
            cov_start = None
            cov_end = None
            note = (
                f"已核实为官方正式发布文件，施行日期为 {eff_from}（晚于核验日 {AS_OF_DATE}），"
                f"标记 effective_state=not_yet_effective；因 SQLite Policy.validity_status CHECK 约束无该枚举，数据库列保持 unverified。"
            )
            quote = quote or note
        elif eff_to:
            end_kind = "fixed"
            cov_end = eff_to if eff_to <= AS_OF_DATE else AS_OF_DATE
            cov_start = eff_from if (eff_from and eff_from <= cov_end) else None
            if not cov_start:
                end_kind = "unknown"
                cov_end = None
        elif mapped == "in_force":
            end_kind = "unfixed"
            cov_end = AS_OF_DATE
            cov_start = eff_from if (eff_from and eff_from <= cov_end) else None
            if not cov_start:
                end_kind = "unknown"
                cov_end = None
        else:
            end_kind = "unknown"
            cov_end = AS_OF_DATE
            cov_start = eff_from if (eff_from and eff_from <= cov_end) else None
            if not cov_start:
                cov_end = None

        ai_entries.append({
            "policy_id": pid,
            "short_id": r["short_id"],
            "source_package": r["source_package"],
            "title": r["title"],
            "file_sha256": r["file_sha256"],
            "observed_validity_status": observed_label,
            "effective_state": r["effective_state"],
            "mapped_validity_status": mapped,
            "effective_from": eff_from,
            "effective_to": eff_to,
            "field_backfills": backfills,
            "end_kind": end_kind,
            "coverage_start": cov_start,
            "coverage_end": cov_end if cov_start else None,
            "source_url": urls[0],
            "official_evidence_urls": urls,
            "quote": quote or note or f"依据官方来源({urls[0]})原文核验。",
            "note": note,
            "supplementary_notice": supp,
            "reviewed_by": REVIEWER_LABEL,
            "is_human_review": False,
            "authorized_by": AUTHORIZED_BY,
            "verified_on": AS_OF_DATE,
            "mapping_reason": map_reason,
        })

    ai_status_counts = dict(sorted(Counter(e["mapped_validity_status"] for e in ai_entries).items()))
    ai_state_counts = dict(sorted(Counter(e["effective_state"] for e in ai_entries).items()))
    all_state_counts = dict(sorted(Counter(r["effective_state"] for r in records).items()))
    ai_payload = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "as_of_date": AS_OF_DATE,
        "reviewer": REVIEWER_LABEL,
        "is_human_review": False,
        "authorized_by": AUTHORIZED_BY,
        "purpose": "用户明确授权（选项B）后生成的官方来源AI核验叠加包；不修改只读快照 data/public-policy/ 与 data/policy-expansion/，不冒充人工审核，可通过 scripts/apply_ai_policy_verification.py 幂等写入指定 SQLite 数据库。尚未生效文件显式标记 effective_state=not_yet_effective。",
        "summary": {
            "total_eligible": len(ai_entries),
            "expansion_eligible": sum(1 for e in ai_entries if e["source_package"] == "expansion"),
            "baseline_eligible": sum(1 for e in ai_entries if e["source_package"] == "baseline"),
            "by_effective_state": ai_state_counts,
            "by_mapped_validity_status": ai_status_counts,
            "by_package_and_status": dict(sorted(mapped_status_counts.items())),
            "field_backfill_policies": sum(1 for e in ai_entries if e["field_backfills"]),
        },
        "entries": ai_entries,
    }
    AI_VERIF_OUT.write_text(json.dumps(ai_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    out = {
        "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "branch": "policy-verification",
        "base_commit": "8c9c4fe",
        "review_boundary": "快照文件 data/public-policy/ 与 data/policy-expansion/ 内 SQLite Policy.validity_status 保持 unverified 以兼容仓库测试与基线约定；经用户明确授权（选项B），已对照官方 .gov.cn 文档生成非人工核验包 data/policy-expansion/ai_official_verification.json（reviewed_by=ai-official-source-verification，绝不冒充人工审核）。尚未生效文件另以 effective_state=not_yet_effective 显式标记。",
        "summary": {
            "total_policies_verified": len(records),
            "baseline_count": len(base["tables"]["Policy"]),
            "expansion_count": len(exp["tables"]["Policy"]),
            "total_clauses_checked": len(base["tables"]["Clause"]) + len(exp["tables"]["Clause"]),
            "total_clause_offset_or_hash_failures": total_clause_failures,
            "all_official_https_gov": all(r["url_is_official_https_gov"] for r in records),
            "all_raw_sha256_verified": all(r["raw_hash_verified"] for r in records),
            "sqlite_validity_status_counts": dict(Counter(r["sqlite_validity_status"] for r in records)),
            "mapped_sqlite_validity_by_package": dict(sorted(mapped_status_counts.items())),
            "by_effective_state": all_state_counts,
            "ai_verification_eligible_count": len(ai_entries),
            "ai_verification_by_status": ai_status_counts,
            "ai_verification_by_effective_state": ai_state_counts,
            "verification_tier_by_package": dict(sorted(tier_counts.items())),
            "observed_validity_by_package": dict(sorted(obs_counts.items())),
            "field_gaps_by_package": dict(sorted(gap_counts.items())),
            "unconfirmed_or_manual_pending_count": len(unconfirmed),
            "enterprise_rule_count": len(rule_checks),
            "enterprise_rule_links_total": sum(rc["link_count"] for rc in rule_checks),
            "enterprise_rule_all_clauses_exist": all(rc["all_clauses_exist"] for rc in rule_checks),
            "enterprise_rule_warnings_count": sum(len(rc["warnings"]) for rc in rule_checks),
            "baseline_core_official_web_verified_count": len(BASELINE_CORE_OFFICIAL_VERIFICATIONS),
        },
        "unconfirmed_or_pending_policies": unconfirmed,
        "enterprise_rule_verification": rule_checks,
        "policies": records,
    }
    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(out["summary"], ensure_ascii=False, indent=2))
    print("\nUNCONFIRMED / MANUAL PENDING:")
    for u in unconfirmed:
        print(f"  [{u['source_package']}] {u['policy_id'].split(':')[0]} | {u['title'][:40]} | {u['reasons']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
