import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from rag.evaluator import Evaluator
from rag.schemas import Question, RubricCriterion, Evaluation, CriterionResult


class EvaluatorRetryTests(unittest.TestCase):
    def setUp(self):
        self.evaluator = Evaluator("test-model")
        self.evaluator.client = Mock()
        self.question = Question(id="q1", prompt="Explain atomicity.", rubric=[
            RubricCriterion(id="r1", description="Atomicity",
                            rating_descriptions={"met": "Correct", "partial": "Incomplete", "not_met": "Incorrect"})
        ])
        self.answer = "All operations commit or none do."
        self.valid = Evaluation(criterion_results=[
            CriterionResult(criterion_id="r1", status="met", student_evidence=self.answer, reason="Correct.")
        ], uncertainty="low").model_dump_json()

    def response(self, content, reason="stop"):
        return SimpleNamespace(message=SimpleNamespace(content=content), done_reason=reason, eval_count=100)

    def evaluate(self):
        return self.evaluator.evaluate(self.question, {}, self.answer, [])

    def test_truncated_json_retries_with_larger_budget(self):
        self.evaluator.client.chat.side_effect = [
            self.response('{"criterion_results": [', "length"), self.response(self.valid)
        ]
        result = self.evaluate()
        self.assertEqual(result.criterion_results[0].status, "met")
        calls = self.evaluator.client.chat.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertGreater(calls[1].kwargs["options"]["num_predict"], calls[0].kwargs["options"]["num_predict"])

    def test_invalid_json_without_length_reason_retries(self):
        self.evaluator.client.chat.side_effect = [self.response("{"), self.response(self.valid)]
        self.assertEqual(self.evaluate().criterion_results[0].status, "met")
        self.assertEqual(self.evaluator.client.chat.call_count, 2)

    def test_wrong_criterion_id_retries(self):
        self.evaluator.client.chat.side_effect = [
            self.response(self.valid.replace('"r1"', '"wrong"')), self.response(self.valid)
        ]
        self.assertEqual(self.evaluate().criterion_results[0].criterion_id, "r1")
        self.assertEqual(self.evaluator.client.chat.call_count, 2)

    def test_exhausted_retries_reject_grade(self):
        self.evaluator.client.chat.return_value = self.response("{")
        with self.assertRaisesRegex(RuntimeError, "not been advanced or graded"):
            self.evaluate()
        self.assertEqual(self.evaluator.client.chat.call_count, 3)

    def test_evidence_validation_retained_after_retry(self):
        self.evaluator.client.chat.side_effect = [
            self.response("{"), self.response(self.valid.replace(self.answer, "Invented evidence"))
        ]
        self.assertEqual(self.evaluate().criterion_results[0].status, "insufficient_evidence")


if __name__ == "__main__":
    unittest.main()
