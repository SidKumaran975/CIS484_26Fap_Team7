# Access-control proof of concept

`access-control-test-roster.xlsx` is used for both course enrollment and exam assignment. Its **Roster** sheet contains the username-only import list. Its **Credentials** sheet contains the five local test logins.

Faculty do not create accounts. An administrator prepares the sample accounts once:

```bash
cd faculty-portal
python seed_test_students.py --reset-existing
```

The included passwords are test credentials only. Do not reuse them for real students.

## Test as faculty

1. Start the application and sign in with a faculty account.
2. Create or open a course.
3. Open the **Students** tab and download `access-control-test-roster.xlsx`.
4. Choose **Import Course Roster** and upload that workbook.
5. Confirm five students appear as enrolled. Upload it again and confirm zero students are added.
6. Open the course's **Exams** tab. Create and publish an exam if needed.
7. On that exam card, choose **Import Roster** and upload the same workbook.
8. Confirm the exam card reports five assigned students. Upload it again and confirm zero students are added.

## Test as students

1. Sign out of the faculty account.
2. Sign in as `oral.student01` with password `Capstone!A01`.
3. Confirm the assigned published exam is listed. Complete identity verification only when you are ready to start the exam; taking the photos alone does not create an exam attempt.
4. Sign out and use a student account that is not assigned to the exam.
5. Confirm the restricted exam is not listed. A direct request to start that exam must return HTTP 404 without revealing whether the exam exists.

Course enrollment does not grant access to every exam. Exam assignment requires course enrollment and grants access only to that published exam. Later roster uploads add students and do not remove earlier assignments. Faculty can use **Student Access** to review or remove individual exam assignments without changing existing attempts or reports.
