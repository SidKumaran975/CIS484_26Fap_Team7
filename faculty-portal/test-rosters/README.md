# Faculty roster test

These two roster files use the same five usernames:

- `student-account-roster.csv` creates missing student accounts and enrolls the students in a course.
- `exam-assignment-roster.xlsx` grants those existing accounts access to one exam.

The included passwords are test credentials only. Do not reuse them for real students.

## Test as faculty

1. Start the application and sign in with a faculty account.
2. Create or open a course.
3. Open the **Students** tab.
4. Download or upload `student-account-roster.csv` under **Student Accounts**.
5. Confirm the result reports five created accounts. Upload the same file again and confirm it reports zero created and five preserved. Existing passwords must remain unchanged.
6. Open the course's **Exams** tab. Create and publish an exam if needed.
7. On that exam card, choose **Add students from Excel**. Download the Excel template there if needed, then upload `exam-assignment-roster.xlsx`.
8. Confirm the exam card reports five assigned students. Uploading the same file again should add zero and keep five assigned.

## Test as students

1. Sign out of the faculty account.
2. Sign in as `oral.student01` with password `Capstone!A01`.
3. Confirm the assigned published exam is listed. Complete identity verification only when you are ready to start the exam; taking the photos alone does not create an exam attempt.
4. Sign out and use a student account that is not in the assignment workbook.
5. Confirm the restricted exam is not listed. A direct request to start that exam must return HTTP 404 without revealing whether the exam exists.

Published exams are private by default. Only assigned students can see or start an exam. Later roster uploads add students and do not remove earlier assignments. Faculty can use **Student Access** on an exam card to review or remove individual assignments without changing existing attempts or reports.
