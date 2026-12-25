"""Run regression tests and attach their output to a readable GitHub check."""
import json
import os
import subprocess
import sys

result = subprocess.run(
    [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_*.py', '-v'],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding='utf-8', errors='replace')
print(result.stdout)

if os.environ.get('GITHUB_EVENT_NAME') == 'push' and os.environ.get('GH_TOKEN'):
    report = {
        'name': 'Desktop test report',
        'head_sha': os.environ['GITHUB_SHA'],
        'status': 'completed',
        'conclusion': 'success' if result.returncode == 0 else 'failure',
        'output': {
            'title': 'Regression test results',
            'summary': '```text\n' + result.stdout[-58000:] + '\n```',
        },
    }
    subprocess.run(
        ['gh', 'api', '--method', 'POST', 'repos/' + os.environ['GITHUB_REPOSITORY'] + '/check-runs', '--input', '-'],
        input=json.dumps(report), encoding='utf-8', stdout=subprocess.DEVNULL, check=False)

raise SystemExit(result.returncode)
