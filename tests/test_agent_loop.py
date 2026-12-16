"""Bounded ReAct KG-RAG loop tests: multi-round progression, tax-type purity, stops, safety, HTTP & reports."""
import base64
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.kg_retrieval import agent_loop, bundle, fixtures, semantic_search
from tests.enterprise_support import material_key
from webapp import app as app_module, core_reports, knowledge_batches, knowledge_evidence as service
from webapp.storage import Store


def _add_clause(db, originals_dir, *, policy_id, clause_id, title, tax_type, content,
                effective_from="2026-01-01", effective_to="2026-12-31",
                validity_status="in_force", region_code="CN"):
    file = originals_dir / f"{policy_id}.txt"
    full_text = f"【纯合成工程样本，非真实政策】\n{content}"
    file.write_text(full_text, encoding="utf-8")
    digest_hex = hashlib.sha256(file.read_bytes()).hexdigest()
    db.execute(
        "INSERT INTO Policy(policy_id,title,document_no,issuer,tax_type,effective_from,effective_to,"
        "validity_status,region_code,source_url,raw_file_path,file_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (policy_id, title, f"合成补-{policy_id}", "工程验收合成机关", tax_type, effective_from, effective_to,
         validity_status, region_code, f"local-fixture://{policy_id}", str(file.resolve()), digest_hex),
    )
    db.execute(
        "INSERT INTO Clause(clause_id,policy_id,clause_label,sort_index,content,source_location,extraction_status) "
        "VALUES (?,?,?,?,?,?,?)",
        (clause_id, policy_id, "第一条", 1, full_text, f"{file.name}:L1", "verified"),
    )


def _confirm_pending(payload):
    return [
        {**{key: need[key] for key in ('gap_type', 'anchor_type', 'anchor_id')},
         'clause_id': need['cited_clause_ids'][0]}
        for need in payload['round_state']['pending_legal_needs'] if need['cited_clause_ids']
    ]


class AgentLoopUnitTests(unittest.TestCase):
    def test_policy_batches_join_only_within_budget_and_keep_reviewed_sources(self):
        package = {'check': {'rule_id': 'R1'}, 'bundle_status': 'needs_review', 'batching': {
            'output_tokens': 4096, 'input_budget': 16000, 'output_budget': 3072, 'part_count': 2}}
        parts = [{'check': package['check'], 'task': {}, 'policy_evidence': [
            {'clause_id': cid, 'text': '本条用于核对企业所得税扣除条件。', 'applicability': 'applicable'}],
            'policy_leads': [{'clause_id': 'other', 'applicability': 'needs_review'}]}
            for cid in ('a', 'b')]
        joined, = knowledge_batches.policy_parts(parts, package)
        self.assertEqual([c['clause_id'] for c in joined['policy_evidence']], ['a', 'b'])
        self.assertEqual(joined['policy_leads'], [])
        parts[0]['policy_evidence'][0]['fragment_count'] = 2
        self.assertEqual(knowledge_batches.policy_parts(parts, package), parts)
        parts[0]['policy_evidence'][0].pop('fragment_count')
        package['batching']['input_budget'] = 256
        self.assertEqual(knowledge_batches.policy_parts(parts, package), parts)

    def test_unreviewed_policy_rule_text_is_not_sent_as_legal_evidence(self):
        part = {
            "check": {"rule_type": "policy_rule", "review_status": "candidate", "rule_id": "R01",
                      "outcome_text": "未审核的规则历史原文"},
            "facts": [{"metric_id": "old"}, {"metric_id": "business", "source_ids": ["S1"]}],
            "conditions": [{"text": "未审核的规则条件"}], "exceptions": [{"text": "未审核的例外"}],
            "policy_evidence": [{"clause_id": "law", "applicability": "applicable",
                                 "clause_label": "第一条", "text": "现行条文正文"}],
            "policy_leads": [{"clause_id": "old-law", "applicability": "needs_review"}],
        }
        package = {**part, "bundle_status": "needs_review", "batching": {"part_count": 1},
                   "metric_definitions": {"old": {"source_schema": "PolicyInterpretation"}}}
        payload = knowledge_batches.payload_for(part, package, fact_only_review=True)
        self.assertNotIn("outcome_text", payload["check"])
        self.assertEqual(payload["conditions"], [])
        self.assertEqual(payload["exceptions"], [])
        self.assertEqual(payload["facts"], [part["facts"][1]])
        self.assertEqual(payload["response_constraints"]["allowed_clause_ids"], ["law"])
        self.assertEqual(payload["response_constraints"]["allowed_source_ids"], ["S1"])
        self.assertIn("outcome_text", part["check"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.originals = Path(self.tmp.name) / "originals"
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        fixtures.seed(self.db, self.originals)
        # Add valid VAT supplemental clauses (1-hop chain CL-VAT-SUP1 -> CL-VAT-SUP2),
        # plus cross-tax PROPERTY clause and expired VAT clause to test filtering.
        _add_clause(
            self.db, self.originals, policy_id="PVAT1", clause_id="CL-VAT-SUP1",
            title="虚构测试：小规模减免补充口径", tax_type="VAT",
            content="增值税小规模优惠适用条件补充说明：符合特定条件可按规定减免，不包括例外交易。",
        )
        _add_clause(
            self.db, self.originals, policy_id="PVAT2", clause_id="CL-VAT-SUP2",
            title="虚构测试：配套实施细则", tax_type="VAT",
            content="本细则进一步明确特殊交易的排除边界与凭证留存要求。",
        )
        _add_clause(
            self.db, self.originals, policy_id="PPROP1", clause_id="CL-PROP-01",
            title="虚构测试：房产税免征口径", tax_type="PROPERTY",
            content="房产税免征适用条件与小规模优惠例外交易无关，仅适用房产税检查。",
        )
        _add_clause(
            self.db, self.originals, policy_id="PEXP1", clause_id="CL-EXP-01",
            title="虚构测试：已失效增值税旧规", tax_type="VAT",
            content="小规模优惠例外交易的旧期适用规则。",
            effective_from="2020-01-01", effective_to="2023-12-31", validity_status="expired",
        )
        self.db.execute(
            "INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,to_type,to_id,evidence_clause_id,review_status) "
            "VALUES ('REL-SUP-12','Clause','CL-VAT-SUP2','HAS_EXCEPTION','Clause','CL-VAT-SUP1','CL-VAT-SUP2','approved')"
        )
        self.db.commit()

    def _package(self, rule_id="R01", topic="收入口径勾稽"):
        task = {"tax_type": "VAT", "region_code": "CN", "period_start": "2026-01-01", "period_end": "2026-01-31", "data_scope": "synthetic"}
        return bundle.build(self.db, task, rule_id, {}, topic=topic, model_dir=Path(self.tmp.name) / "no-model")

    def _retriever(self):
        db = self.db

        class LocalRetriever:
            def frontier(self, known_ids, rejected_ids, entity_ids):
                return agent_loop.graph_frontier(db, known_ids, rejected_ids, entity_ids)

            def search(self, task, query, keywords, known_ids, rejected_ids, *, round_number, trigger_gap_type):
                res = agent_loop.retrieve_policy(db, query, keywords, task["tax_type"], model_dir=Path(self_dir) / "no-model")
                hits = res["hits"]
                obs = agent_loop.observe_candidates(
                    db, task, [h["clause_id"] for h in hits], known_ids, rejected_ids,
                    round_number=round_number, trigger_gap_type=trigger_gap_type,
                    pre_rejected_tax_ids=res["tax_rejected_ids"],
                )
                obs["retrieved_count"] = res["total_fused"]
                return obs

            def expand(self, task, anchor_type, anchor_id, relation_types, known_ids, rejected_ids, *, round_number, trigger_gap_type):
                res = agent_loop.expand_graph(db, anchor_type, anchor_id, relation_types)
                hits = res["hits"]
                obs = agent_loop.observe_candidates(
                    db, task, [h["clause_id"] for h in hits], known_ids, rejected_ids,
                    round_number=round_number, trigger_gap_type=trigger_gap_type,
                )
                obs["retrieved_count"] = len(hits)
                return obs

        self_dir = self.tmp.name
        return LocalRetriever()

    def test_tax_type_prefilter_drops_cross_tax_noise_and_tracks_rejection(self):
        res = agent_loop.retrieve_policy(
            self.db, "房产税免征适用条件", ["免征", "适用条件", "小规模优惠"], "VAT",
            model_dir=Path(self.tmp.name) / "no-model",
        )
        hit_ids = {h["clause_id"] for h in res["hits"]}
        self.assertNotIn("CL-PROP-01", hit_ids)
        self.assertIn("CL-PROP-01", res["tax_rejected_ids"])

    def test_multi_round_react_progression_and_graph_expansion_reaches_sufficient(self):
        pkg = self._package()
        # Simulate missing exception/supporting context in Round 1 so deterministic score < 85
        pkg["gaps"].append({"code": "exception_review", "message": "例外原文待补全"})
        pkg["supporting_materials"] = [{"source_id": "SUP-01", "text": "合同补充约定小规模免征特殊情形"}]
        r1_assessments = [{"type": "insufficient_evidence", "text": "待核实例外", "clause_ids": ["CL01"], "required_materials": []}]

        pkg["policy_leads"].extend(
            {"clause_id": f"BASE-LEAD-{index}", "applicability": "needs_review", "text": "原有线索"}
            for index in range(15)
        )
        r1_assessments *= 6
        reflect_calls = []

        def reflect_fn(payload):
            reflect_calls.append(payload)
            rnd = payload["round_state"]["round"]
            if rnd == 1:
                return {
                    "checklist": {
                        "tax_type_aligned": True,
                        "core_behavior_covered": True,
                        "exceptions_grounded": False,
                        "cross_references_resolved": False,
                        "supporting_clues_covered": False,
                    },
                    "missing_legal_needs": [{
                        "gap_type": "exception_clause",
                        "anchor_type": "clause",
                        "anchor_id": "CL01",
                        "reason": "缺少小规模优惠例外补充口径",
                        "action": "retrieve_policy",
                        "query": "增值税小规模优惠适用条件补充说明",
                        "keywords": ["小规模优惠", "补充说明"],
                        "relation_types": [],
                    }],
                }, "reflect-model"
            if rnd == 2:
                contents = payload["known_clauses_index"]
                self.assertEqual(len(contents), 15)
                self.assertIn("CL-VAT-SUP1", [item["clause_id"] for item in contents[:6]])
                claims = payload["prior_assessments"]
                self.assertEqual(len(claims), 6)
                self.assertIn("CL-VAT-SUP1", claims[0]["clause_ids"])
                self.assertEqual(contents[0]["discovered_in_round"], 2)
                # The newly found clause can anchor another graph expansion.
                frontier_anchors = {f["anchor_id"]: f["unexpanded_relations"] for f in payload["graph_frontier"]}
                self.assertIn("CL-VAT-SUP1", frontier_anchors)
                self.assertIn("HAS_EXCEPTION", frontier_anchors["CL-VAT-SUP1"])
                return {
                    "checklist": {
                        "tax_type_aligned": True,
                        "core_behavior_covered": True,
                        "exceptions_grounded": False,
                        "cross_references_resolved": False,
                        "supporting_clues_covered": True,
                    },
                    "missing_legal_needs": [{
                        "gap_type": "cross_reference",
                        "anchor_type": "clause",
                        "anchor_id": "CL-VAT-SUP1",
                        "reason": "展开配套例外细则",
                        "action": "expand_graph",
                        "query": "",
                        "keywords": [],
                        "relation_types": ["HAS_EXCEPTION"],
                    }],
                }, "reflect-model"
            return {
                "checklist": {
                    "tax_type_aligned": True,
                    "core_behavior_covered": True,
                    "exceptions_grounded": True,
                    "cross_references_resolved": True,
                    "supporting_clues_covered": True,
                },
                "missing_legal_needs": [],
                "resolved_legal_needs": _confirm_pending(payload),
            }, "reflect-model"

        def delta_fn(round_number, added_clauses, prior):
            cids = [c["clause_id"] for c in added_clauses]
            return {
                "calls": 1,
                "model": "delta-model",
                "batch_result": {
                    "batch_id": f"delta-{round_number}",
                    "round": round_number,
                    "clause_ids": cids,
                    "status": "completed",
                    "model": "delta-model",
                    "assessments": [{
                        "type": "insufficient_evidence",
                        "text": f"第{round_number}轮补充分析。",
                        "rule_id": pkg["check"]["rule_id"],
                        "clause_ids": cids,
                        "source_ids": [],
                        "amounts": [],
                        "dates": [],
                        "required_materials": [],
                    }],
                },
            }

        res = agent_loop.run(
            pkg, r1_assessments,
            deadline=1e12, retriever=self._retriever(), reflect_fn=reflect_fn, delta_analyze_fn=delta_fn,
            max_rounds=4,
        )
        loop = res["agent_loop"]
        self.assertEqual(loop["rounds_executed"], 3)
        self.assertEqual(loop["stop_reason"], "score_sufficient")
        self.assertGreaterEqual(loop["final_score"], 85)
        added_ids = [c["clause_id"] for c in loop["supplemental_clauses"]]
        self.assertIn("CL-VAT-SUP1", added_ids)
        self.assertIn("CL-VAT-SUP2", added_ids)
        self.assertNotIn("CL-PROP-01", added_ids)
        self.assertNotIn("CL-EXP-01", added_ids)
        self.assertEqual(len(loop["delta_batch_results"]), 2)
        # Ensure Round 1 rejection summary of cross-tax/expired hits was recorded on round 1 trace
        self.assertGreaterEqual(loop["rounds"][0]["rejection_summary"]["tax_type_mismatch"], 1)

    def test_high_score_does_not_hide_exception_gap_and_empty_graph_uses_local_search(self):
        package = self._package()
        package["gaps"] = [{"code": "exception_review", "message": "例外原文待核"}]
        checklist = dict.fromkeys(agent_loop.CHECKLIST_KEYS, True)
        need = {
            "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
            "reason": "核实例外", "action": "expand_graph", "relation_types": ["INTERPRETS"],
            "query": "增值税小规模优惠适用条件补充说明", "keywords": ["小规模优惠", "补充说明"],
        }

        def reflect(payload):
            if payload["round_state"]["round"] == 1:
                self.assertIn("exception_review", payload["check_summary"]["unresolved_legal_gap_codes"])
                return {"checklist": {**checklist, "exceptions_grounded": False}, "missing_legal_needs": [need]}, "m"
            self.assertEqual(payload["check_summary"]["unresolved_legal_gap_codes"], [])
            return {"checklist": checklist, "missing_legal_needs": [],
                    "resolved_legal_needs": _confirm_pending(payload)}, "m"

        def delta(round_number, added, _):
            self.assertEqual(round_number, 2)
            cids = [clause["clause_id"] for clause in added]
            self.assertIn("CL-VAT-SUP1", cids)
            self.assertNotIn("CL-PROP-01", cids)
            self.assertNotIn("CL-EXP-01", cids)
            return {"calls": 1, "batch_result": {"assessments": [{"text": "例外条款", "clause_ids": cids}]}}

        self.assertEqual(agent_loop.DEFAULT_MAX_ROUNDS, 3)
        result = agent_loop.run(package, [], deadline=1e12, retriever=self._retriever(),
                                reflect_fn=reflect, delta_analyze_fn=delta)
        loop = result["agent_loop"]
        self.assertEqual(loop["max_rounds"], 3)
        self.assertEqual(loop["stop_reason"], "score_sufficient")
        self.assertGreaterEqual(loop["rounds"][0]["score"], agent_loop.SCORE_THRESHOLD)
        actions = loop["rounds"][0]["planned_actions"]
        self.assertEqual([action["action"] for action in actions], ["expand_graph", "retrieve_policy"])
        self.assertEqual(actions[1]["fallback_from"], "expand_graph")
        self.assertEqual(actions[1]["query"], need["query"])
        self.assertEqual(result["calls_added"], 3)

        # One remaining call cannot cover both a draft and its mandatory review.
        limited = agent_loop.run(package, [], deadline=1e12, retriever=self._retriever(),
                                 reflect_fn=reflect, delta_analyze_fn=delta, max_calls=2, delta_call_budget=2)
        self.assertEqual(limited['calls_added'], 1)
        self.assertEqual(limited['agent_loop']['stop_reason'], 'budget_exhausted')
        self.assertEqual(limited['agent_loop']['delta_batch_results'], [])

        def rejected_delta(*_):
            return {'calls': 2, 'batch_result': {'assessments': [], 'discarded_assessments': 2}}

        rejected = agent_loop.run(package, [], deadline=1e12, retriever=self._retriever(),
                                  reflect_fn=reflect, delta_analyze_fn=rejected_delta, delta_call_budget=2)
        self.assertEqual(rejected['calls_added'], 3)
        self.assertEqual(rejected['agent_loop']['stop_reason'], 'no_grounded_delta')
        self.assertEqual(rejected['agent_loop']['delta_batch_results'][0]['discarded_assessments'], 2)
        self.assertTrue(rejected['agent_loop']['unresolved_legal_needs'])

        retriever = self._retriever()
        pending = [{'clause_id': f'pending-{i}', 'applicability': 'needs_review', 'text': '待审核条款'}
                   for i in range(agent_loop.MAX_CLAUSES_PER_ROUND)]
        with patch.object(retriever, 'expand', return_value={
                'added_clauses': pending, 'rejection_summary': {}, 'rejected_ids': []}):
            result = agent_loop.run(package, [], deadline=1e12, retriever=retriever,
                                    reflect_fn=reflect, delta_analyze_fn=delta)
        first_round = result['agent_loop']['rounds'][0]
        self.assertEqual(first_round['planned_actions'][1]['fallback_from'], 'expand_graph')
        self.assertIn('CL-VAT-SUP1', first_round['added_clause_ids'])
        self.assertLessEqual(len(first_round['added_clause_ids']), agent_loop.MAX_CLAUSES_PER_ROUND)

        def reflect_with_wrong_reference(payload):
            output, model = reflect(payload)
            if output.get("resolved_legal_needs"):
                output["resolved_legal_needs"][0]["clause_id"] = "CL01"
            return output, model

        unresolved = agent_loop.run(package, [], deadline=1e12, retriever=self._retriever(),
                                    reflect_fn=reflect_with_wrong_reference, delta_analyze_fn=delta)["agent_loop"]
        self.assertEqual(unresolved["stop_reason"], "legal_gap_unresolved")
        self.assertEqual(unresolved["unresolved_legal_needs"][0]["gap_type"], "exception_clause")

    def test_required_inapplicable_clause_stays_open_with_all_positive_checklist(self):
        package = self._package()
        package["gaps"] = [{"code": "required_clause_inapplicable", "clause_id": "missing", "message": "必需条款不适用"}]
        result = agent_loop.run(
            package, [], deadline=1e12, retriever=self._retriever(),
            reflect_fn=lambda _: ({"checklist": dict.fromkeys(agent_loop.CHECKLIST_KEYS, True),
                                   "missing_legal_needs": []}, "m"),
            delta_analyze_fn=lambda *_: self.fail("缺少可执行动作时不能发起增量复审"),
        )["agent_loop"]
        self.assertGreaterEqual(result["final_score"], agent_loop.SCORE_THRESHOLD)
        self.assertEqual(result["stop_reason"], "legal_gap_unresolved")

    def test_tax_type_unaligned_prevents_early_stop_even_when_score_is_high(self):
        pkg = self._package()
        pkg["gaps"] = []
        r1 = [{"type": "insufficient_evidence", "text": "初审", "clause_ids": ["CL01"], "required_materials": []}]

        def reflect_fn(payload):
            return {
                "checklist": {
                    "tax_type_aligned": False,  # 60 det + 32 checklist = 92 >= 85, yet tax_type_aligned=False!
                    "core_behavior_covered": True,
                    "exceptions_grounded": True,
                    "cross_references_resolved": True,
                    "supporting_clues_covered": True,
                },
                "missing_legal_needs": [{
                    "gap_type": "tax_type_mismatch",
                    "anchor_type": "clause",
                    "anchor_id": "CL01",
                    "reason": "核实增值税实体条款",
                    "action": "retrieve_policy",
                    "query": "旧期适用规则",
                    "keywords": ["旧期适用规则"],
                    "relation_types": [],
                }],
            }, "m"

        res = agent_loop.run(
            pkg, r1, deadline=1e12, retriever=self._retriever(), reflect_fn=reflect_fn,
            delta_analyze_fn=lambda *a: {"calls": 1, "model": "m", "batch_result": None},
            max_rounds=4,
        )
        # Only CL-EXP-01 matches "旧期适用规则", which is expired -> added_clauses == [] -> halts via no_new_valid_clauses!
        self.assertEqual(res["agent_loop"]["stop_reason"], "no_new_valid_clauses")
        self.assertEqual(res["agent_loop"]["rounds_executed"], 1)
        self.assertGreaterEqual(res["agent_loop"]["final_score"], 85)

    def test_round_limit_and_fact_blocked_and_budget_stops(self):
        pkg = self._package()
        pkg["gaps"] = [{"code": "metric_missing", "metric_id": "M01", "message": "缺少申报销售额"}]
        r1 = [{"type": "insufficient_evidence", "text": "缺企业数据", "clause_ids": ["CL01"], "required_materials": ["申报表"]}]

        # Pure fact gaps do not invoke the planner or the graph tools.
        res_fact = agent_loop.run(
            pkg, r1, deadline=1e12, retriever=None,
            reflect_fn=lambda _: self.fail("pure fact gap should not call the planner"),
            delta_analyze_fn=lambda *a: self.fail("pure fact gap should not call delta analysis"), max_rounds=4,
        )
        self.assertEqual(res_fact["agent_loop"]["stop_reason"], "fact_blocked")
        self.assertEqual(res_fact["calls_added"], 0)

        pkg["gaps"] = [{"code": "exception_review", "message": "例外待核"}]
        # 2. Budget exhausted
        res_budget = agent_loop.run(
            pkg, r1, deadline=0, retriever=self._retriever(),
            reflect_fn=lambda p: self.fail("should not call reflect when budget exhausted"),
            delta_analyze_fn=lambda *a: {"calls": 0}, max_rounds=4,
        )
        self.assertEqual(res_budget["agent_loop"]["stop_reason"], "budget_exhausted")

        # 3. Round limit reached (max_rounds=2)
        calls = 0

        def reflect_need(p):
            nonlocal calls
            calls += 1
            return {
                "checklist": {
                    "tax_type_aligned": True, "core_behavior_covered": True,
                    "exceptions_grounded": False, "cross_references_resolved": False, "supporting_clues_covered": False,
                },
                "missing_legal_needs": [{
                    "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
                    "reason": "补查", "action": "retrieve_policy",
                    "query": "增值税小规模优惠适用条件补充说明", "keywords": ["小规模优惠"], "relation_types": [],
                }],
            }, "m"

        res_limit = agent_loop.run(
            pkg, r1, deadline=1e12, retriever=self._retriever(), reflect_fn=reflect_need,
            delta_analyze_fn=lambda r, added, p: {"calls": 1, "model": "m", "batch_result": {"batch_id": "b", "round": r, "clause_ids": [c["clause_id"] for c in added], "status": "completed", "model": "m", "assessments": []}},
            max_rounds=2,
        )
        self.assertEqual(res_limit["agent_loop"]["stop_reason"], "round_limit_reached")
        self.assertEqual(res_limit["agent_loop"]["rounds_executed"], 2)

    def test_validate_reflection_blocks_fabricated_anchors_digits_and_duplicates(self):
        anchors = {"clause": ["CL01"], "source": [], "entity": []}
        base_chk = {k: True for k in agent_loop.CHECKLIST_KEYS}
        # Fabricated anchor_id
        with self.assertRaises(ValueError):
            agent_loop.validate_reflection({
                "checklist": base_chk,
                "missing_legal_needs": [{
                    "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL999",
                    "reason": "fake", "action": "retrieve_policy", "query": "增值税免征规定", "keywords": ["免征"], "relation_types": [],
                }],
            }, anchors, set())
        # Digits or article numbers in query
        with self.assertRaises(ValueError):
            agent_loop.validate_reflection({
                "checklist": base_chk,
                "missing_legal_needs": [{
                    "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
                    "reason": "digits", "action": "retrieve_policy", "query": "第三条免征100万元", "keywords": ["免征"], "relation_types": [],
                }],
            }, anchors, set())
        # Duplicate query already executed is silently dropped
        item = {
            "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
            "reason": "dup", "action": "retrieve_policy", "query": "增值税免征适用范围", "keywords": ["免征"], "relation_types": [],
        }
        sig = agent_loop.action_signature(item)
        validated = agent_loop.validate_reflection({"checklist": base_chk, "missing_legal_needs": [item]}, anchors, {sig})
        self.assertEqual(validated["missing_legal_needs"], [])

    def test_explicit_citation_uses_local_lookup_and_scope_validation(self):
        title = "增值税凭证核对办法（试行）"
        _add_clause(self.db, self.originals, policy_id="P-DIRECT", clause_id="CL-DIRECT", title=title,
                    tax_type="VAT", content="查询范围内的凭证核对口径。")
        _add_clause(self.db, self.originals, policy_id="P-OTHER", clause_id="CL-OTHER", title=title + "实施条例",
                    tax_type="VAT", content="相似文件名下不同的凭证核对口径。")
        self.db.execute("UPDATE Clause SET clause_label='第十三条' WHERE clause_id IN ('CL-DIRECT', 'CL-OTHER')")
        self.db.commit()
        package = self._package()
        materials = [{"source_id": "SUP-01", "text": f"对应《{title}》第１３条"}]
        package["supporting_materials"] = materials
        checklist = dict.fromkeys(agent_loop.CHECKLIST_KEYS, True)
        raw = {"checklist": checklist, "missing_legal_needs": []}
        anchors = {"source": ["SUP-01"], "clause": [], "entity": []}
        state = {"round": 1, "max_rounds": 3, "executed_labels": [], "last_rejection_summary": {}}
        payload = agent_loop.build_reflect_payload(package, state, [], [], [])
        citation, = payload["available_citations"]
        self.assertEqual(citation, "《增值税凭证核对办法(试行)》第13条")
        self.assertEqual(agent_loop._available_citations("按照中华人民共和国个人所得税法第六条核对", []),
                         ["《中华人民共和国个人所得税法》第六条"])
        need = {
            "gap_type": "cross_reference", "anchor_type": "source", "anchor_id": "SUP-01",
            "reason": "逐条核对适用依据", "action": "expand_graph", "query": citation,
            "keywords": [], "relation_types": ["INTERPRETS"],
        }
        raw["missing_legal_needs"].append(need)
        with self.assertRaises(ValueError):
            agent_loop.validate_reflection(raw, anchors, set())
        verified = agent_loop.validate_reflection(raw, anchors, set(), available_citations=[citation])
        plan, = verified["missing_legal_needs"]
        self.assertEqual(plan["action"], "retrieve_policy")
        self.assertEqual(plan["relation_types"], [])

        with (patch.object(agent_loop.keyword_search, "search", side_effect=AssertionError("unexpected keyword search")),
              patch.object(agent_loop.semantic_search, "search", side_effect=AssertionError("unexpected semantic search"))):
            matches = agent_loop.retrieve_policy(self.db, plan["query"], [], "VAT")
            self.assertEqual([hit["clause_id"] for hit in matches["hits"]], ["CL-DIRECT"])
            self.assertEqual(matches["hits"][0]["route"], "exact_citation")
            wrong_tax = agent_loop.retrieve_policy(self.db, plan["query"], [], "EIT")
            self.assertEqual(wrong_tax["tax_rejected_ids"], ["CL-DIRECT"])
            self.assertEqual(wrong_tax["hits"], [])
            missing = agent_loop.retrieve_policy(self.db, "《增值税凭证核对办法(试行)》第14条", [], "VAT")
            self.assertEqual(missing["hits"], [])

        excluded = agent_loop.observe_candidates(
            self.db, {**package["task"], "period_start": "2025-01-01", "period_end": "2025-01-31"},
            ["CL-DIRECT"], set(), set(), round_number=2, trigger_gap_type="cross_reference",
        )
        self.assertEqual(excluded["added_clauses"], [])
        self.assertEqual(excluded["rejected_ids"], ["CL-DIRECT"])

    def test_compound_planner_query_uses_its_first_focused_legal_term(self):
        item = {
            "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
            "reason": "查免税销售额核算", "action": "retrieve_policy",
            "query": "增值税免税销售额单独核算、农产品采购进项抵扣凭证",
            "keywords": ["免税销售额", "进项抵扣凭证"], "relation_types": [],
        }
        raw = {"checklist": dict.fromkeys(agent_loop.CHECKLIST_KEYS, True), "missing_legal_needs": [item]}
        result = agent_loop.validate_reflection(raw, {"clause": ["CL01"]}, set())
        need, = result["missing_legal_needs"]
        self.assertEqual(need["query"], "增值税免税销售额单独核算")
        self.assertEqual(need["keywords"], ["免税销售额"])
        item["query"] = "增值税免税销售额单独核算"
        result = agent_loop.validate_reflection(raw, {"clause": ["CL01"]}, set())
        self.assertEqual(result["missing_legal_needs"][0]["keywords"], ["免税销售额"])

    def test_heading_shell_clauses_filtered_from_frontier_expand_and_search(self):
        _add_clause(
            self.db, self.originals, policy_id="PCHAP1", clause_id="CL-CHAP-01",
            title="虚构测试：章节目录壳", tax_type="VAT",
            content="第三章　应纳税额\r\n",
        )
        self.db.execute(
            "UPDATE Clause SET clause_label='第三章 应纳税额', content='第三章\u3000应纳税额\r\n' WHERE clause_id='CL-CHAP-01'"
        )
        self.db.execute(
            "INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,to_type,to_id,evidence_clause_id,review_status) "
            "VALUES ('REL-CHAP-01','Clause','CL01','HAS_SUBCLAUSE','Clause','CL-CHAP-01','CL01','approved')"
        )
        self.db.commit()
        frontier = agent_loop.graph_frontier(self.db, {"CL01"}, set())
        self.assertEqual([f for f in frontier if f["anchor_id"] == "CL01"], [])
        expanded = agent_loop.expand_graph(self.db, "clause", "CL01", ["HAS_SUBCLAUSE"])
        self.assertEqual([h["clause_id"] for h in expanded["hits"]], [])
        searched = agent_loop.retrieve_policy(
            self.db, "第三章 应纳税额", ["应纳税额"], "VAT",
            model_dir=Path(self.tmp.name) / "no-model",
        )
        self.assertNotIn("CL-CHAP-01", {h["clause_id"] for h in searched["hits"]})
        # Also block heading shells pulled indirectly via dependency_closure (parent_clause_id)
        self.db.execute("UPDATE Clause SET parent_clause_id='CL-CHAP-01' WHERE clause_id='CL-VAT-SUP1'")
        self.db.commit()
        obs = agent_loop.observe_candidates(
            self.db,
            {"tax_type": "VAT", "region_code": "CN", "period_start": "2026-01-01", "period_end": "2026-01-31", "data_scope": "synthetic"},
            ["CL-VAT-SUP1", "CL-CHAP-01"],
            {"CL01"},
            set(),
            round_number=2,
            trigger_gap_type="cross_reference",
        )
        added_ids = [c["clause_id"] for c in obs["added_clauses"]]
        self.assertIn("CL-VAT-SUP1", added_ids)
        self.assertNotIn("CL-CHAP-01", added_ids)

    def test_validate_reflection_drops_near_duplicate_queries_keeps_distinct(self):
        anchors = {"clause": ["CL01"], "source": [], "entity": []}
        base_chk = {k: True for k in agent_loop.CHECKLIST_KEYS}
        executed = ["增值税农产品采购进项税额抵扣与免税项目进项税额转出规则"]
        near_dup = {
            "gap_type": "supporting_fact_rule", "anchor_type": "clause", "anchor_id": "CL01",
            "reason": "近似重复查询", "action": "retrieve_policy",
            "query": "增值税农产品进项税额抵扣与免税项目进项税额转出规则",
            "keywords": ["农产品", "进项税额转出"], "relation_types": [],
        }
        distinct = {
            "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
            "reason": "确实有新概念需要补检", "action": "retrieve_policy",
            "query": "固定资产兼用于免税项目进项抵扣划分规定",
            "keywords": ["固定资产", "兼用于免税"], "relation_types": [],
        }
        validated = agent_loop.validate_reflection(
            {"checklist": base_chk, "missing_legal_needs": [near_dup, distinct]},
            anchors, set(), executed_queries=executed,
        )
        self.assertEqual([n["query"] for n in validated["missing_legal_needs"]], [distinct["query"]])

    def test_score_converged_stops_optional_follow_up_without_progress(self):
        pkg = self._package()
        pkg["gaps"] = [{"code": "supporting_validity_review", "message": "额外口径待复核"}]
        pkg["supporting_materials"] = [{"source_id": "SUP-01", "text": "补充业务说明"}]
        r1 = [{"type": "insufficient_evidence", "text": "初审", "clause_ids": ["CL01"], "required_materials": []}]
        delta_calls = []

        def reflect_fn(payload):
            rnd = payload["round_state"]["round"]
            if rnd == 1:
                return {
                    "checklist": {
                        "tax_type_aligned": True, "core_behavior_covered": True,
                        "exceptions_grounded": True, "cross_references_resolved": True, "supporting_clues_covered": False,
                    },
                    "missing_legal_needs": [{
                        "gap_type": "supporting_fact_rule", "anchor_type": "clause", "anchor_id": "CL01",
                        "reason": "补查例外", "action": "retrieve_policy",
                        "query": "增值税小规模优惠适用条件补充说明", "keywords": ["小规模优惠"], "relation_types": [],
                    }],
                }, "m"
            return {
                "checklist": {
                    "tax_type_aligned": True, "core_behavior_covered": True,
                    "exceptions_grounded": True, "cross_references_resolved": True, "supporting_clues_covered": False,
                },
                "missing_legal_needs": [{
                    "gap_type": "supporting_fact_rule", "anchor_type": "clause", "anchor_id": "CL01",
                    "reason": "继续查", "action": "retrieve_policy",
                    "query": "增值税特殊交易排除边界的配套实施细则",
                    "keywords": ["特殊交易"], "relation_types": [],
                }],
            }, "m"

        def delta_fn(rnd, added, prior):
            delta_calls.append(rnd)
            return {
                "calls": 1, "model": "m",
                "batch_result": {
                    "batch_id": f"b-{rnd}", "round": rnd, "clause_ids": [c["clause_id"] for c in added],
                    "status": "completed", "model": "m", "assessments": [],
                },
            }

        res = agent_loop.run(
            pkg, r1, deadline=1e12, retriever=self._retriever(), reflect_fn=reflect_fn,
            delta_analyze_fn=delta_fn, max_rounds=4, score_threshold=95,
        )
        loop = res["agent_loop"]
        self.assertEqual(loop["stop_reason"], "score_converged")
        self.assertEqual(loop["rounds_executed"], 3)
        self.assertEqual(len(delta_calls), 2)
        self.assertEqual(loop["rounds"][-1]["score"], loop["rounds"][1]["score"])

    def test_reflection_retry_recovers_and_fallback_preserves_prior_score(self):
        pkg = self._package()
        pkg["gaps"].append({"code": "exception_review", "message": "例外待核"})
        r1 = [{"type": "insufficient_evidence", "text": "初审", "clause_ids": ["CL01"], "required_materials": []}]

        # Case A: invalid Round 1 output recovers on 1-time retry
        attempts = {"n": 0}

        def reflect_recover(payload):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return "{not-valid-json", "m"
            if "validation_retry_hint" in payload["round_state"]:
                return {
                    "checklist": {
                        "tax_type_aligned": True, "core_behavior_covered": True,
                        "exceptions_grounded": False, "cross_references_resolved": False, "supporting_clues_covered": True,
                    },
                    "missing_legal_needs": [{
                        "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
                        "reason": "重试后补查", "action": "retrieve_policy",
                        "query": "增值税小规模优惠适用条件补充说明", "keywords": ["小规模优惠"], "relation_types": [],
                    }],
                }, "m"
            return {
                "checklist": {k: True for k in agent_loop.CHECKLIST_KEYS},
                "missing_legal_needs": [],
                "resolved_legal_needs": _confirm_pending(payload),
            }, "m"

        res_rec = agent_loop.run(
            pkg, r1, deadline=1e12, retriever=self._retriever(), reflect_fn=reflect_recover,
            delta_analyze_fn=lambda rnd, added, prior: {
                "calls": 1, "model": "m",
                "batch_result": {
                    "batch_id": f"b-{rnd}", "round": rnd, "clause_ids": [c["clause_id"] for c in added],
                    "status": "completed", "model": "m", "assessments": [{"text": "已复核例外", "clause_ids": [c["clause_id"] for c in added]}],
                },
            },
            max_rounds=3,
        )
        self.assertEqual(res_rec["agent_loop"]["stop_reason"], "score_sufficient")
        self.assertEqual(res_rec["calls_added"], 4)  # 2 reflect (incl. 1 retry) + 1 delta + 1 round-2 reflect

        # Case B: Round 2 fails both attempts -> reflect_fallback preserves Round 1 verified score
        turn = {"n": 0}

        def reflect_fail_r2(payload):
            turn["n"] += 1
            if turn["n"] == 1:
                return {
                    "checklist": {
                        "tax_type_aligned": True, "core_behavior_covered": True,
                        "exceptions_grounded": False, "cross_references_resolved": False, "supporting_clues_covered": True,
                    },
                    "missing_legal_needs": [{
                        "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
                        "reason": "首轮补查", "action": "retrieve_policy",
                        "query": "增值税小规模优惠适用条件补充说明", "keywords": ["小规模优惠"], "relation_types": [],
                    }],
                }, "m"
            return "still-bad", "m"

        res_fb = agent_loop.run(
            pkg, r1, deadline=1e12, retriever=self._retriever(), reflect_fn=reflect_fail_r2,
            delta_analyze_fn=lambda rnd, added, prior: {
                "calls": 1, "model": "m",
                "batch_result": {
                    "batch_id": f"b-{rnd}", "round": rnd, "clause_ids": [c["clause_id"] for c in added],
                    "status": "completed", "model": "m", "assessments": [],
                },
            },
            max_rounds=3,
        )
        fb_loop = res_fb["agent_loop"]
        self.assertEqual(fb_loop["stop_reason"], "reflect_fallback")
        self.assertEqual(fb_loop["rounds_executed"], 2)
        self.assertEqual(fb_loop["final_score"], fb_loop["rounds"][0]["score"])
        self.assertEqual(fb_loop["rounds"][1]["checklist"], fb_loop["rounds"][0]["checklist"])
        self.assertTrue(fb_loop["rounds"][1].get("fallback"))


@material_key
class AgentLoopHTTPTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"TAXPEARLS_FIELD_KEY": base64.b64encode(b"a" * 32).decode()})
        env.start()
        self.addCleanup(env.stop)
        startup = patch("src.public_policy_package.bootstrap", return_value={"status": "fixture"})
        startup.start()
        self.addCleanup(startup.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "test.db"
        self.originals = Path(self.tmp.name) / "originals"
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        fixtures.seed(db, self.originals)
        _add_clause(
            db, self.originals, policy_id="PVAT1", clause_id="CL-VAT-SUP1",
            title="虚构测试：特殊情形例外补充指引", tax_type="VAT",
            content="纳税人发生特殊情形免税核对时，须留存对应例外交易凭证与说明材料。",
        )
        db.commit()
        db.close()
        self.store = Store(self.path)
        patched = patch.object(app_module, "store", self.store)
        patched.start()
        self.addCleanup(patched.stop)
        self.store.create_user("kg-admin", "Knowledge-test-2026!", "管理员", "org_admin", "org-a")
        self.client = TestClient(app_module.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        token = self.store.authenticate("kg-admin", "Knowledge-test-2026!")[1]
        self.client.cookies.set(app_module.COOKIE_NAME, token)

    def _task(self, *, with_support=False):
        from tests.test_core_inputs import TAX, book
        created = self.client.post("/api/enterprise/input-tasks", json={
            "company_name": "纯合成测试企业", "tax_no": TAX,
            "start_date": "2026-01-01", "end_date": "2026-01-31", "applicable_forms": [],
            "taxpayer_type": "general",
        })
        self.assertEqual(created.status_code, 200, created.text)
        task = created.json()
        uploaded = self.client.post(
            f"/api/enterprise/input-tasks/{task['id']}/files",
            data={"expected_revision": task["revision"], "material_type": "vat_declaration"},
            files={"files": ("合成.xlsx", book("vat_declaration"))},
        )
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        if not with_support:
            return uploaded.json()
        extra = self.client.post(
            f"/api/enterprise/input-tasks/{task['id']}/files",
            data={"expected_revision": uploaded.json()["revision"], "material_type": "supporting_material"},
            files={"files": ("补充说明.csv", b"note,value\ncontract,synthetic supporting note\n")},
        )
        self.assertEqual(extra.status_code, 200, extra.text)
        return extra.json()

    def _gate(self):
        model, _ = semantic_search.available()
        return patch.object(service, "acceptance_gate", return_value={
            "passed": True, "model_fingerprints": [model.fingerprint if model else None],
        })

    def test_taxpayer_scope_filters_checks_and_preserves_only_current_results(self):
        checks = self.client.get("/api/knowledge/checks?enterprise=true&taxpayer_type=general").json()
        by_code = {row["rule_code"]: row["rule_id"] for row in checks}
        self.assertNotIn("R-025", by_code)
        task = self._task()
        base = f"/api/enterprise/input-tasks/{task['id']}"

        def change_scope(revision, kind):
            fields = {key: task["task"][key] for key in ("company_name", "tax_no", "start_date", "end_date")}
            response = self.client.post(base + "/scope", json={
                **fields, "expected_revision": revision, "taxpayer_type": kind, "confirm": True,
            })
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        def retrieve(revision, code):
            return self.client.post("/api/knowledge/retrieve", json={
                "rule_id": by_code[code], "task_id": task["id"], "expected_revision": revision,
            })

        general = change_scope(task["revision"], "general")
        for code in ("R-005", "R-009"):
            response = retrieve(general["revision"], code)
            self.assertEqual(response.status_code, 200, response.text)
            general["revision"] = response.json()["revision"]
            self.assertEqual(response.json()["bundle"]["task"]["taxpayer_type"], "general")
        small = change_scope(general["revision"], "small_scale")
        self.assertNotIn(by_code["R-005"], small["tax_checks"])
        self.assertTrue(small["tax_checks"][by_code["R-009"]]["stale"])
        self.assertEqual(retrieve(small["revision"], "R-005").status_code, 422)
        refused = self.client.post("/api/knowledge/check-runs", json={
            "task_id": task["id"], "expected_revision": small["revision"],
            "rule_ids": [by_code["R-005"]], "use_ai": True,
        })
        self.assertEqual(refused.status_code, 422, refused.text)
        rechecked = self.client.post(base + "/recheck", json={"expected_revision": small["revision"]})
        self.assertEqual(rechecked.status_code, 200, rechecked.text)
        self.assertEqual(rechecked.json()["changed_rule_ids"], [by_code["R-009"]])
        self.assertEqual(rechecked.json()["tax_checks"][by_code["R-009"]]["bundle"]["task"]["taxpayer_type"], "small_scale")

    def test_missing_enterprise_data_is_reported_without_forcing_a_citation(self):
        task = self._task()
        with (self._gate(), patch.object(service, "task_check_ids", return_value=None),
              patch("webapp.knowledge._chat_json", return_value=({"assessments": []}, "model")) as provider):
            response = self.client.post("/api/knowledge/retrieve", json={
                "rule_id": "R01", "task_id": task["id"], "expected_revision": task["revision"],
                "region_code": "CN-33", "use_ai": True,
            })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        report = result["ai"]
        self.assertTrue(report["validated"])
        self.assertEqual(report["status"], "needs_review")
        self.assertGreater(provider.call_count, 0)
        for call in provider.call_args_list:
            prompt, payload, *_ = call.args
            self.assertEqual(prompt, service.FACT_LIMITED_ANALYSIS_PROMPT)
            self.assertTrue(payload["response_constraints"]["allowed_clause_ids"])
        note, = report["assessments"]
        self.assertEqual(note["type"], "insufficient_evidence")
        self.assertEqual(note["clause_ids"], [])
        missing = [fact["name"] for fact in result["bundle"]["facts"]
                   if fact["state"] != "known" and not fact["is_calculation"]]
        self.assertTrue(missing)
        self.assertTrue(all(any(item.startswith(name) for item in note["required_materials"]) for name in missing))
        self.assertEqual(report["batch_summary"]["assessments"], [note])
        service.validate_saved_analysis(report, result["bundle"])
        note["required_materials"].clear()
        with self.assertRaises(ValueError):
            service.validate_saved_analysis(report, result["bundle"])

    def test_http_retrieve_and_check_runs_persist_agent_loop_and_preserve_recheck_hash(self):
        # The whole method runs against synthetic fixture rules (R01/R03) that
        # live outside the rules/ directory, so the identity allowlist built
        # from effective_rules() can never contain them. Identity filtering is
        # covered by test_taxpayer_scope_filters_* with real catalogue rules.
        identity_filter = patch("webapp.knowledge_evidence.task_check_ids", return_value=None)
        identity_filter.start()
        self.addCleanup(identity_filter.stop)
        task = self._task(with_support=True)
        reflect_turn = {"n": 0}

        def chat_provider(system, payload, failure, **kwargs):
            if system == service.POLICY_SUPPORT_PROMPT:
                claim, = payload['claims']
                if claim['sentences'] != ['纯合成增量补充说明，已引用补充条款。']:
                    return {'supported': []}, 'source-review'
                key = next(cid for cid in claim['source_ids']
                           if '特殊情形免税核对' in payload['sources'][cid]['text'])
                return {'supported': [{'id': claim['id'], 'keep': 1, 'source_ids': [key]}]}, 'source-review'
            if "missing_legal_needs" in system:
                reflect_turn["n"] += 1
                if reflect_turn["n"] == 1:
                    return {
                        "checklist": {
                            "tax_type_aligned": True, "core_behavior_covered": True,
                            "exceptions_grounded": False, "cross_references_resolved": False, "supporting_clues_covered": True,
                        },
                        "missing_legal_needs": [{
                            "gap_type": "exception_clause", "anchor_type": "clause", "anchor_id": "CL01",
                            "reason": "补充检索特殊情形例外交易凭证指引", "action": "retrieve_policy",
                            "query": "特殊情形免税例外交易凭证留存指引", "keywords": ["特殊情形", "例外交易凭证"],
                            "relation_types": [],
                        }],
                    }, "reflect-provider"
                return {
                    "checklist": {k: True for k in agent_loop.CHECKLIST_KEYS},
                    "missing_legal_needs": [],
                    "resolved_legal_needs": _confirm_pending(payload),
                }, "reflect-provider"
            if "自主补检增量复审" in system:
                cids = payload["response_constraints"]["allowed_clause_ids"]
                self.assertEqual(cids, [f"L{index}" for index in range(1, len(cids) + 1)])
                self.assertEqual(cids, [clause["clause_id"] for clause in payload["policy_leads"]])
                self.assertTrue(all("clause_ids" not in prior for prior in payload["prior_assessments"]))
                scoped = {
                    "type": payload["response_constraints"]["required_type"],
                    "text": "纯合成增量补充说明，已引用补充条款。",
                    "rule_id": payload["check"]["rule_id"],
                    "clause_ids": cids,
                    "source_ids": [], "amounts": [], "dates": [], "required_materials": [],
                }
                return {"assessments": [
                    {**scoped, "text": "越界引用。", "clause_ids": [cids[0], "CL01"]},
                    scoped,
                    {**scoped, "text": "金额不能脱离证据直接引用。", "amounts": [{"metric_id": "invalid", "value": "5"}]},
                ]}, "delta-provider"
            evidence = [*payload["policy_evidence"], *payload["policy_leads"]]
            return {"assessments": [{
                "type": payload["response_constraints"]["required_type"],
                "text": "纯合成测试初审说明，请核对原始依据。",
                "rule_id": payload["check"]["rule_id"],
                "clause_ids": [evidence[0]["clause_id"]] if evidence else [],
                "source_ids": [], "amounts": [], "dates": [], "required_materials": [],
            }]}, "unit-test-provider"

        with self._gate(), patch("webapp.knowledge._chat_json", side_effect=chat_provider):
            resp = self.client.post("/api/knowledge/retrieve", json={
                "rule_id": "R01", "task_id": task["id"], "expected_revision": task["revision"],
                "region_code": "CN-33", "use_ai": True, "agent_max_rounds": 4,
            })
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        ai = data["ai"]
        self.assertTrue(ai["validated"])
        self.assertIn("agent_loop", ai)
        self.assertEqual(ai["agent_loop"]["stop_reason"], "score_sufficient")
        self.assertEqual(ai["agent_loop"]["rounds_executed"], 2)
        round1_ids = {c["clause_id"] for c in [*data["bundle"]["policy_evidence"], *data["bundle"]["policy_leads"]]}
        self.assertNotIn("CL-VAT-SUP1", round1_ids)
        if semantic_search.available()[0] is not None:
            self.assertIn("CL-VAT-SUP1", {e["clause_id"] for e in data["bundle"]["retrieval_trace"]["excluded"]
                                          if e["stage"] == "relevance"})
        self.assertIn("CL-VAT-SUP1", [c["clause_id"] for c in ai["agent_loop"]["supplemental_clauses"]])
        delta, = ai["agent_loop"]["delta_batch_results"]
        self.assertEqual(delta["discarded_assessments"], 2)
        kept, = delta["assessments"]
        self.assertIn("CL-VAT-SUP1", kept["clause_ids"])
        self.assertNotIn("CL01", kept["clause_ids"])
        self.assertEqual(kept["clause_ids"], ["CL-VAT-SUP1"])
        self.assertIn("CL-VAT-SUP1", delta["clause_ids"])
        self.assertEqual(ai["models"].count("delta-provider"), 1)
        # Saved analysis validation must pass including delta batches and batch_summary
        service.validate_saved_analysis(ai, data["bundle"])
        # Export report evidence must include cited supplemental clause
        ev_ids = {item["clause_id"] for item in core_reports.report_evidence(data)}
        self.assertIn("CL-VAT-SUP1", ev_ids)
        # Recheck must NOT mark unchanged bundle as changed
        recheck = self.client.post(
            f"/api/enterprise/input-tasks/{task['id']}/recheck",
            json={"expected_revision": data["revision"]},
        )
        self.assertEqual(recheck.status_code, 200, recheck.text)
        self.assertEqual(recheck.json()["changed_rule_ids"], [])
        self.assertEqual(recheck.json()["reused_rule_ids"], ["R01"])

        # Also test multi-rule streaming check-runs with agent_max_rounds=4 (no SQLite lock issues)
        task2 = self._task(with_support=True)
        reflect_turn["n"] = 0
        with self._gate(), patch("webapp.knowledge._chat_json", side_effect=chat_provider):
            run_resp = self.client.post("/api/knowledge/check-runs", json={
                "task_id": task2["id"], "expected_revision": task2["revision"],
                "rule_ids": ["R01", "R03"], "region_code": "CN-33", "use_ai": True, "agent_max_rounds": 4,
            })
        self.assertEqual(run_resp.status_code, 200, run_resp.text)
        events = [json.loads(line) for line in run_resp.text.splitlines()]
        self.assertEqual(events[-1]["type"], "complete", events)
        saved = self.client.get(f"/api/enterprise/input-tasks/{task2['id']}").json()
        self.assertIn("agent_loop", saved["tax_checks"]["R01"]["ai"])
        self.assertIn("agent_loop", saved["tax_checks"]["R03"]["ai"])


class StructuralAndTaxTypeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.originals = Path(self.tmp.name) / "originals"
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(self.db.close)
        fixtures.seed(self.db, self.originals)
        _add_clause(
            self.db, self.originals, policy_id="PPROP-LOOP", clause_id="CL-PROP-LOOP",
            title="虚构测试：房产税计税依据", tax_type="PROPERTY",
            content="房产税依照房产原值一次减除规定比例后的余值计算缴纳。",
        )
        file_p01 = Path(self.db.execute("SELECT raw_file_path FROM Policy WHERE policy_id='P01'").fetchone()[0])
        self.db.execute(
            "INSERT INTO Clause(clause_id,policy_id,parent_clause_id,clause_label,sort_index,content,source_location,extraction_status) "
            "VALUES ('CL01-SUB','P01','CL01','第一条第二款',99,'【纯合成工程样本】\n第一条第二款补充细化条款。',?,'verified')",
            (f"{file_p01.name}:L1",),
        )
        self.db.execute(
            "INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,to_type,to_id,evidence_clause_id,review_status) "
            "VALUES ('REL-SUB-CAND','Clause','CL01','HAS_SUBCLAUSE','Clause','CL01-SUB','CL01','candidate')"
        )
        _add_clause(
            self.db, self.originals, policy_id="PVAT-EX", clause_id="CL-VAT-EX",
            title="虚构测试：增值税例外条款", tax_type="VAT",
            content="特定例外交易不适用免税。",
        )
        self.db.execute(
            "INSERT INTO Relationship(relationship_id,from_type,from_id,relation_type,to_type,to_id,evidence_clause_id,effective_from,review_status) "
            "VALUES ('REL-EX-CAND','Clause','CL-VAT-EX','INTERPRETS','Clause','CL01','CL-VAT-EX','2026-01-01','candidate')"
        )
        self.db.commit()

    def test_consistent_candidate_subclause_skips_pending_edge_reason_while_exception_keeps_it(self):
        task = {"tax_type": "VAT", "region_code": "CN", "period_start": "2026-01-01",
                "period_end": "2026-01-31", "data_scope": "synthetic"}
        sub_res = agent_loop.expand_graph(self.db, "clause", "CL01", ["HAS_SUBCLAUSE"])
        sub_obs = agent_loop.observe_candidates(
            self.db, task, [h["clause_id"] for h in sub_res["hits"]], ["CL01"], [],
            round_number=1, trigger_gap_type="cross_reference",
            candidate_edge_ids={h["clause_id"] for h in sub_res["hits"] if h.get("candidate_edge")},
        )
        sub_clause = next(c for c in sub_obs["added_clauses"] if c["clause_id"] == "CL01-SUB")
        self.assertNotIn("通过待审核图谱关系扩展获得，须人工复核。", sub_clause["reasons"])

        ex_res = agent_loop.expand_graph(self.db, "clause", "CL01", ["INTERPRETS"])
        ex_obs = agent_loop.observe_candidates(
            self.db, task, [h["clause_id"] for h in ex_res["hits"]], ["CL01"], [],
            round_number=1, trigger_gap_type="cross_reference",
            candidate_edge_ids={h["clause_id"] for h in ex_res["hits"] if h.get("candidate_edge")},
        )
        ex_clause = next(c for c in ex_obs["added_clauses"] if c["clause_id"] == "CL-VAT-EX")
        self.assertEqual(ex_clause["applicability"], "needs_review")
        self.assertIn("通过待审核图谱关系扩展获得，须人工复核。", ex_clause["reasons"])

        from webapp import policy_graph as pg
        pg.review_relationships(
            self.db, ["REL-EX-CAND"], reviewer="reviewer", note="核验解释边", allow_change_relations=True
        )
        ex_after = agent_loop.expand_graph(self.db, "clause", "CL01", ["INTERPRETS"])
        ex_obs_after = agent_loop.observe_candidates(
            self.db, task, [h["clause_id"] for h in ex_after["hits"]], ["CL01"], [],
            round_number=2, trigger_gap_type="cross_reference",
            candidate_edge_ids={h["clause_id"] for h in ex_after["hits"] if h.get("candidate_edge")},
        )
        ex_clause_after = next(c for c in ex_obs_after["added_clauses"] if c["clause_id"] == "CL-VAT-EX")
        self.assertNotIn("通过待审核图谱关系扩展获得，须人工复核。", ex_clause_after["reasons"])

    def test_retrieve_policy_accepts_property_tax_type(self):
        res = agent_loop.retrieve_policy(
            self.db, "房产税计税依据余值", ["房产税", "余值"], "PROPERTY",
            model_dir=Path(self.tmp.name) / "no-model",
        )
        self.assertIn("CL-PROP-LOOP", {h["clause_id"] for h in res["hits"]})

    def test_retrieve_policy_keeps_unsplit_mixed_and_filters_explicit_mixed(self):
        _add_clause(
            self.db, self.originals, policy_id="PMIX-UNSPLIT", clause_id="CL-MIX-UNSPLIT",
            title="虚构测试：小微企业六税两费减免", tax_type="MIXED",
            content="小型微利企业减按规定比例缴纳企业所得税与六税两费。",
        )
        _add_clause(
            self.db, self.originals, policy_id="PMIX-SPLIT", clause_id="CL-MIX-SPLIT",
            title="虚构测试：仅含增值税城建税公告", tax_type="MIXED",
            content="小型微利企业增值税与城建税附征减免政策。",
        )
        self.db.execute(
            "UPDATE Policy SET tax_types_json=? WHERE policy_id='PMIX-SPLIT'",
            (json.dumps(["VAT", "URBAN_MAINTENANCE"]),),
        )
        self.db.commit()
        res = agent_loop.retrieve_policy(
            self.db, "小型微利企业减免", ["小型微利企业", "六税两费"], "EIT",
            model_dir=Path(self.tmp.name) / "no-model",
        )
        hit_ids = {h["clause_id"] for h in res["hits"]}
        self.assertIn("CL-MIX-UNSPLIT", hit_ids)
        self.assertNotIn("CL-MIX-SPLIT", hit_ids)
        self.assertIn("CL-MIX-SPLIT", res["tax_rejected_ids"])
