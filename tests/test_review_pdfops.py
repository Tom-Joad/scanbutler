"""Output of the OCR programs that isn't UTF-8."""

import sys

from scanbutler import pdfops


def test_run_group_survives_output_that_is_not_utf8():
    script = "import sys; sys.stderr.buffer.write(b'font Stra\\xdfe missing\\n'); sys.stdout.buffer.write(b'\\xff ok')"
    result = pdfops.run_group([sys.executable, "-c", script], 30)

    assert result.returncode == 0
    assert "font Stra" in result.stderr and "missing" in result.stderr
    assert result.stdout.endswith("ok")
