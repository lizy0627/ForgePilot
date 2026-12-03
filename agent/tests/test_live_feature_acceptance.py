"""Rehearse the paid feature runner through its approval files using only fixture models."""
import asyncio
import json
import os
from pathlib import Path
import sys

import pytest

from test_bootstrap_execution import calculator_models

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from live_feature_acceptance import run_feature


@pytest.mark.asyncio
async def test_delivered_feature_rebuilds_and_matches_examples(tmp_path):
    output = Path(os.environ.get("FORGEPILOT_FEATURE_EVIDENCE", tmp_path / "evidence")).resolve()
    _, gateway, _ = calculator_models()

    async def confirm_reviews():
        for name in ("initialize", "execution", "delivery"):
            path = output / f"{name}-review.json"
            while not path.exists():
                await asyncio.sleep(.1)
            package = json.loads(path.read_text(encoding="utf-8"))
            decision = Path(package["response_path"])
            temporary = decision.with_suffix(".fixture-decision")
            temporary.write_text(json.dumps(package["required_response"]), encoding="utf-8")
            temporary.replace(decision)

    decisions = asyncio.create_task(confirm_reviews())
    try:
        result = await run_feature(gateway, output, lambda name: print(name, flush=True), fixture_parent=tmp_path)
        assert result["status"] == "passed", result
        assert result["commit"] and result["tests_passed"] > 0
        assert [r["stdout"] for r in result["examples"]] == ["0.3", "-5", "0"]
    finally:
        decisions.cancel()
        await asyncio.gather(decisions, return_exceptions=True)
