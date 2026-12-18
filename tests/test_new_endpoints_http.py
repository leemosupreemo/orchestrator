"""Today's endpoints through the real server over HTTP (routing, methods, status codes and the job files they change), so a
route that clashes with another (as `jobs/<id>/scope` once did) or is never reached shows up here, not only in function tests."""
import json
import unittest

from tests import test_web_ui as web_tests

UI = web_tests.UI_HEADERS


class NewEndpointTests(web_tests.ServerTestCase):
    def save(self, job):
        (self.root / ".orchestrator" / "jobs" / f"{job['job_id']}.json").write_text(json.dumps(job))

    def job(self, job_id):
        return json.loads((self.root / ".orchestrator" / "jobs" / f"{job_id}.json").read_text())

    def test_scope_answer_settles_a_held_job_and_the_old_scope_route_is_still_the_file_scope(self):
        self.save({"job_id": "held", "title": "Startup", "status": "human-needed", "clarification_asker": "scope",
                   "human_clarification_question": "What should this job make?",
                   "scope_check": {"planner_said": "report", "request": "Why is startup slow?"}})
        res, data = self.request("POST", "/api/jobs/held/scope-answer", body={"scope": "production"}, headers=UI)
        self.assertEqual(res.status, 200, data)
        self.assertEqual((self.job("held")["status"], self.job("held")["scope_check"]["answer"]), ("planned", "production"))
        res, _ = self.request("POST", "/api/jobs/held/scope-answer", body={"scope": "production"}, headers=UI)
        self.assertEqual(res.status, 409)                                    # answered once
        res, _ = self.request("POST", "/api/jobs/held/scope", body={"op": "accept", "paths": []}, headers=UI)
        self.assertEqual(res.status, 400)                                    # the file-scope endpoint, not the answer

    def test_a_required_part_is_added_over_http_and_a_finished_job_refuses_one(self):
        self.save({"job_id": "open", "title": "Lobby", "status": "executing", "type": "feature"})
        res, data = self.request("POST", "/api/jobs/open/parts", body={"summary": "Private lobbies"}, headers=UI)
        self.assertEqual(res.status, 201, data)
        self.assertIn(data["part"], self.job("open")["deferred_job_ids"])
        res, data = self.request("GET", "/api/jobs/open/relate")
        self.assertEqual((res.status, data["part_refusal"]), (200, ""))
        self.save({"job_id": "done", "title": "Login", "status": "completed", "type": "feature"})
        res, data = self.request("POST", "/api/jobs/done/parts", body={"summary": "More"}, headers=UI)
        self.assertEqual(res.status, 409, data)

    def test_activity_measures_and_new_job_measures(self):
        self.save({"job_id": "a", "continuations": 2, "clarification_history": [{"question": "Should I proceed?", "answer": "Yes", "auto": True, "routed": "permission"}]})
        res, data = self.request("GET", "/api/activity/measures")
        self.assertEqual(res.status, 200, data)
        self.assertEqual((data["continuations"], data["pauses_avoided"]), (2, 1))
        res, data = self.request("GET", "/api/new-job/measures")
        self.assertEqual((res.status, data["jobs"]), (200, 0))

    def test_the_alignment_check_needs_an_architecture_and_the_checkpoint_decision_needs_a_reason(self):
        res, data = self.request("POST", "/api/architecture/audit", body={}, headers=UI)
        self.assertEqual(res.status, 400, data)
        self.assertIn("no architecture to check against", str(data).lower())
        self.save({"job_id": "mp", "title": "Multiplayer", "deferred_job_ids": ["p2", "p3", "p4"],
                   "checkpoints": [{"completed": ["p2"], "decision": "escalate", "summary": "Your call.", "findings": []}]})
        res, data = self.request("POST", "/api/jobs/mp/outcome", body={"op": "checkpoint", "target": "latest", "reason": ""}, headers=UI)
        self.assertEqual(res.status, 400, data)
        res, data = self.request("POST", "/api/jobs/mp/outcome", body={"op": "checkpoint", "target": "latest", "reason": "Fine as it is"}, headers=UI)
        self.assertEqual(res.status, 200, data)
        self.assertEqual(self.job("mp")["checkpoints"][-1]["resolved"]["reason"], "Fine as it is")


if __name__ == "__main__":
    unittest.main()
