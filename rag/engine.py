from .analytics import analytics_stage, current_run
from .config import Settings
from .course import load_assessment
from .evaluator import Evaluator, choose_action, wording_key
from .index import CourseIndex
from .schemas import AssessmentDefinition, CourseStatus, Evaluation, CriterionResult
from .sessions import SessionStore


class AssessmentEngine:
    def __init__(
        self,
        settings: Settings,
        assessment: AssessmentDefinition | None = None,
        exam_id: str | None = None,
    ):
        self.settings = settings
        self.settings.prepare_runtime_dirs()
        self.assessment = assessment or load_assessment(settings.course_content_dir)
        self.exam_id = exam_id
        self.index = CourseIndex(settings.vector_db_path, settings.embed_model)
        self.evaluator = Evaluator(settings.evaluation_model)
        self.sessions = SessionStore(settings.session_db_path)
        self.progress_callback = lambda stage: None

    def close(self) -> None:
        self.index.close()

    def status(self) -> CourseStatus:
        manifest = self.index.status()
        indexed_for_course = manifest.get("course_id") == self.assessment.course_id
        embedding_matches = manifest.get("embedding_model") == self.settings.embed_model
        ready = self.index.exists() and indexed_for_course and embedding_matches
        message = "Course is ready."
        if not ready:
            message = "Course content must be published before starting an assessment."
        return CourseStatus(
            ready=ready,
            course_id=self.assessment.course_id,
            title=self.assessment.title,
            question_count=len(self.assessment.questions),
            document_count=int(manifest.get("document_count", 0)),
            chunk_count=int(manifest.get("chunk_count", 0)),
            indexed_at=manifest.get("indexed_at"),
            message=message,
        )

    def publish_course(self) -> CourseStatus:
        assessment = load_assessment(self.settings.course_content_dir)
        self.index.rebuild(
            self.settings.course_content_dir,
            assessment.course_id,
        )
        self.assessment = assessment
        return self.status()

    def start_session(self, student: dict | None = None) -> dict:
        status = self.status()
        if not status.ready:
            raise RuntimeError(status.message)
        question = self.assessment.questions[0]
        prompt = question.spoken_prompt or question.prompt
        student = student or {}
        session = self.sessions.create(
            self.assessment.course_id,
            self.exam_id,
            student_id=student.get("id"),
            student_username=student.get("username"),
            student_name=student.get("display_name"),
            initial_prompt=prompt,
        )
        interaction_id = self.sessions.prepare_interaction(session['id'], question.id, prompt, question.prompt)
        return {
            "session_id": session["id"],
            "interaction_id": interaction_id,
            "question_id": question.id,
            "question_number": 1,
            "question_count": len(self.assessment.questions),
            "prompt": prompt,
            "completed": False,
        }

    def submit_response(self, session_id: str, transcript: str, recording: dict | None = None, *, timed_out: bool = False) -> dict:
        transcript = transcript.strip()
        if not transcript and not timed_out:
            raise ValueError("No speech was detected. Please record the answer again.")

        session = self.sessions.get(session_id)
        if session["completed"]:
            raise ValueError("This assessment session is already complete.")

        question_index = int(session["question_index"])
        follow_up_count = int(session["follow_up_count"])
        question = self.assessment.questions[question_index]
        current_prompt = str(session.get("current_prompt") or question.prompt)
        objectives = {
            objective_id: self.assessment.objectives[objective_id]
            for objective_id in question.objectives
        }
        exchanges = self.sessions.exchanges_for_question(session_id, question.id)
        exchanges.append({"question": current_prompt, "answer": transcript})
        combined_response = "\n".join(x["answer"] for x in exchanges if x["answer"].strip())
        query = "\n".join(
            [
                f"Question: {question.prompt}",
                "Objectives: " + " ".join(objectives.values()),
                f"Student response: {combined_response}",
            ]
        )
        if timed_out and not combined_response:
            # No answer is evidence of no demonstrated attainment, not an AI judgment.
            retrieved = []
            evaluation = Evaluation(
                criterion_results=[CriterionResult(criterion_id=c.id, status="insufficient_evidence",
                    reason="Time expired without a spoken answer.") for c in question.rubric],
                uncertainty="high", uncertainty_reason="No student response was available."
            )
        else:
            self.progress_callback("Retrieving relevant course material…")
            with analytics_stage("retrieval"):
                retrieved = self.index.search(query, self.settings.top_k)
            self.progress_callback("Evaluating your answer…")
            with analytics_stage("rubric_evaluation"):
                evaluation = self.evaluator.evaluate(
                    question,
                    self.assessment.objectives,
                    combined_response,
                    retrieved,
                    exchanges=exchanges,
                )
        recorder = current_run()
        if recorder is not None:
            recorder.add_metric("retrieved_chunks", len(retrieved))
            recorder.add_metric("student_response_words", len(transcript.split()))
        required = {criterion.id for criterion in question.rubric if criterion.required}
        action = "move_on" if timed_out else choose_action(
            evaluation,
            required,
            follow_up_count,
            self.settings.max_follow_ups,
        )

        if action == "move_on":
            next_index = question_index + 1
            completed = next_index >= len(self.assessment.questions)
            next_prompt = ""
            next_question_id = None
            next_number = None
            if not completed:
                next_question = self.assessment.questions[next_index]
                next_prompt = next_question.spoken_prompt or next_question.prompt
                next_question_id = next_question.id
                next_number = next_index + 1
            progress = (next_index, 0, completed)
        else:
            completed = False
            next_question_id = question.id
            next_number = question_index + 1
            self.progress_callback("Generating follow-up question wording…")
            next_prompt = evaluation.suggested_follow_up.strip()
            if not wording_key(next_prompt) or wording_key(next_prompt) in {wording_key(x["question"]) for x in exchanges}:
                with analytics_stage("follow_up_generation"):
                    next_prompt = self.evaluator.generate_follow_up(
                        question, combined_response, evaluation, current_prompt, exchanges=exchanges
                    )
            progress = (question_index, follow_up_count + 1, False)

        saved_evaluation = evaluation.model_dump()
        saved_evaluation["cumulative"] = True
        saved_evaluation["timed_out"] = timed_out
        saved_evaluation["attainment_metrics"] = [
            {"criterion_id": c.id, "text": c.description, "rating_descriptions": c.rating_descriptions,
             **({"scope": c.scope} if c.scope else {})}
            for c in question.rubric if c.rating_descriptions
        ]
        turn_id = self.sessions.record_turn_and_update(
            session_id=session_id,
            question_id=question.id,
            prompt=current_prompt,
            transcript=transcript,
            evaluation=saved_evaluation,
            retrieved=[chunk.model_dump() for chunk in retrieved],
            action=action,
            question_index=progress[0],
            follow_up_count=progress[1],
            completed=progress[2],
            next_prompt=next_prompt,
            recording=recording,
        )
        interaction_id = None
        if not completed:
            essential = self.assessment.questions[progress[0]].prompt if action == "move_on" else None
            if action != 'move_on':
                concepts = evaluation.missing_concepts or evaluation.misconceptions
                if not concepts:
                    missed = {r.criterion_id for r in evaluation.criterion_results if r.status != 'met'}
                    concepts = [r.description for r in question.rubric if r.id in missed]
                essential = evaluation.follow_up_essential_question.strip() or (
                    'Explain ' + '; '.join(concepts) + '.' if concepts else question.prompt
                )
            interaction_id = self.sessions.prepare_interaction(session_id, next_question_id, next_prompt, essential)
        return {
            "session_id": session_id,
            "interaction_id": interaction_id,
            "turn_id": turn_id,
            "question_id": question.id,
            "transcript": transcript,
            "action": action,
            "evaluation": evaluation.model_dump(),
            "next_question_id": next_question_id,
            "question_number": next_number,
            "question_count": len(self.assessment.questions),
            "next_prompt": next_prompt,
            "completed": completed,
        }
