"""Offline loader discovery and launcher propagation, without a GPU or database."""
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pipeline
from rag import cuda_runtime


class CudaRuntimeTests(unittest.TestCase):
    def test_discovers_namespace_package_libraries_without_importing_nvidia(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for package in ('cublas', 'cudnn'):
                (root/'nvidia'/package/'lib').mkdir(parents=True)
            with patch.object(cuda_runtime.sys, 'platform', 'linux'), \
                 patch.object(cuda_runtime.sysconfig, 'get_path', return_value=temp), \
                 patch.object(cuda_runtime.site, 'getsitepackages', return_value=[temp]), \
                 patch.object(cuda_runtime.site, 'ENABLE_USER_SITE', False):
                self.assertEqual(cuda_runtime.library_paths(), [
                    str((root/'nvidia'/'cublas'/'lib').resolve()),
                    str((root/'nvidia'/'cudnn'/'lib').resolve())])

    def test_missing_packages_and_non_linux_are_no_ops(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(cuda_runtime.sysconfig, 'get_path', return_value=temp), \
             patch.object(cuda_runtime.site, 'getsitepackages', return_value=[]), \
             patch.object(cuda_runtime.site, 'ENABLE_USER_SITE', False):
            for platform in ('linux', 'win32', 'darwin'):
                with patch.object(cuda_runtime.sys, 'platform', platform):
                    self.assertEqual(cuda_runtime.library_paths(), [])

    def test_launcher_uses_stt_interpreter_and_sets_both_child_environments(self):
        faculty, student = Mock(), Mock()
        faculty.poll.return_value = student.poll.return_value = 0
        student.wait.return_value = 0
        with patch.object(pipeline, 'preflight'), \
             patch.object(pipeline.signal, 'signal'), \
             patch.object(pipeline, 'STT_PYTHON', '/stt-venv/bin/python'), \
             patch.object(pipeline, 'STT_PORT', '8400'), \
             patch.object(pipeline, 'FACULTY_PORT', '8401'), \
             patch.object(pipeline.subprocess, 'check_output', return_value='/cuda/lib\n') as query, \
             patch.object(pipeline.subprocess, 'Popen', side_effect=[faculty, student]) as spawn, \
             patch.dict(os.environ, {'LD_LIBRARY_PATH': '/existing/lib'}), \
             patch.dict('sys.modules', {'rag.bootstrap': SimpleNamespace(prepare_database=lambda: None)}):
            pipeline.main()
        self.assertEqual(query.call_args.args[0][0], '/stt-venv/bin/python')
        for call in spawn.call_args_list:
            env = call.kwargs['env']
            self.assertEqual(env['LD_LIBRARY_PATH'], '/cuda/lib' + os.pathsep + '/existing/lib')
            self.assertEqual(env['STT_PORT'], '8400')
            self.assertEqual(env['PORT'], '8401')


if __name__ == '__main__':
    unittest.main()
