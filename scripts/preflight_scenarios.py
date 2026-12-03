"""Release 6.2 scenarios. 'plan' and 'prepare' are offline. 'run' uses real services."""
import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from uuid import UUID, uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from acceptance_budget import BudgetTransport, RequestBudget
from acceptance_revalidation import total_output_parameter
from forgepilot.agents.registry import AgentRegistry
from forgepilot.desktop_configuration import default_config_path, read_config, read_configured_key
from forgepilot.errors import ForgePilotError
from forgepilot.mcp_tools.config import TAVILY_ENDPOINT
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration, SecretResolver
from live_mission_functional import _save, run_mission


CRITERIA = {
    "chat": ["Create a new MCP setting via probe and save", "Submit a synthetic web question without a repository",
             "A successful allowed tool, source URL and assistant citation belong to the same request"],
    "bug": ["Compile the synthetic CMake repository and observe the named public test fail",
            "Approve the exact analysis and scope", "CMake, public CTest and the independent protected cases pass",
            "Independent review recommends delivery", "Export the patch and preserve the original Git tree"],
    "feature": ["Start in an empty directory", "Preview and confirm initialization and the reviewed plan",
                "Confirm delivery to the disposable Git repository", "Rebuild the delivered commit, run CTest and check preset CLI inputs/outputs"],
}


class ModelTransport(BudgetTransport):
    async def handle_async_request(self, request):
        try:
            return await super().handle_async_request(request)
        except ForgePilotError as exc:
            if exc.code == "llm_budget":
                with self.ledger.transaction():
                    self.ledger.db.execute("INSERT INTO stops VALUES(?,?)", (self.label(), exc.code))
            raise


class McpBudgetTransport(httpx.AsyncBaseTransport):
    """Debit each HTTP attempt before dispatch, including probe, discovery and teardown."""
    def __init__(self, ledger, maximum, label, inner):
        self.ledger, self.maximum, self.label, self.inner = ledger, maximum, label, inner

    async def handle_async_request(self, request):
        if request.url != httpx.URL(TAVILY_ENDPOINT):
            raise ValueError("MCP request escaped the configured endpoint")
        with self.ledger.transaction():
            used, = self.ledger.db.execute("SELECT count(*) FROM mcp_attempts").fetchone()
            if used < self.maximum:
                self.ledger.db.execute("INSERT INTO mcp_attempts VALUES(?,?)", (self.label, request.method))
            else:
                self.ledger.db.execute("INSERT INTO stops VALUES(?,?)", (self.label, "mcp_budget"))
        if used >= self.maximum:
            raise ForgePilotError("mcp_budget", "Campaign MCP HTTP-attempt allowance exhausted")
        try:
            return await self.inner.handle_async_request(request)
        except httpx.TransportError:
            with self.ledger.transaction():
                self.ledger.db.execute("INSERT INTO stops VALUES(?,?)", (self.label, "mcp_network"))
            raise

    async def aclose(self):
        await self.inner.aclose()


def checked_proxy(value):
    url = httpx.URL(value)
    if url.scheme not in ("http", "https") or not url.host or url.userinfo or url.query or url.fragment or url.path != "/":
        raise argparse.ArgumentTypeError("Specify an HTTP(S) proxy origin without credentials")
    return str(url)


def prepare(args):
    if not 0 < args.model_tokens < 2**63 or not 0 < args.mcp_requests < 2**63 or args.max_output_tokens < 1:
        raise ValueError("Model and MCP limits must be positive")
    raw = args.model_config.read_bytes()
    configuration = ModelConfiguration.from_json(raw, preserve_output_limits=True)
    configuration.router().resolve("chat")
    AgentRegistry(router=configuration.router())
    for profile in configuration.profiles:
        url = httpx.URL(profile.base_url)
        if (url.scheme, url.host, url.port) != ("https", "ark.cn-beijing.volces.com", None):
            raise ValueError("No verified total-output contract for this provider")
        total_output_parameter(profile.model)
    if not configuration.enforce_review_family_separation:
        raise ValueError("Mission acceptance requires the independent reviewer")
    manifest = {"schema": 1, "scenarios": CRITERIA, "model_config": str(args.model_config.resolve()),
                "model_config_sha256": sha256(raw).hexdigest(), "model_tokens": args.model_tokens,
                "max_output_tokens": args.max_output_tokens, "mcp_requests": args.mcp_requests,
                "proxy": args.proxy, "mcp_endpoint": TAVILY_ENDPOINT, "mcp_tool": args.mcp_tool,
                "launcher_config": str(args.launcher_config.resolve()),
                "mcp_server_id": str(args.mcp_server_id) if args.mcp_server_id else None, "embedding_requests": 0}
    root = args.campaign.resolve()
    root.mkdir(parents=True, exist_ok=False)
    budget = RequestBudget(root / "usage.sqlite", args.model_tokens)
    try:
        with budget.transaction():
            budget.db.execute("CREATE TABLE mcp_attempts (attempt TEXT NOT NULL, method TEXT NOT NULL)")
            budget.db.execute("CREATE TABLE stops (attempt TEXT NOT NULL, reason TEXT NOT NULL)")
            budget.db.execute("CREATE TABLE manifest (digest TEXT NOT NULL)")
            budget.db.execute("INSERT INTO manifest VALUES(?)", (manifest_digest(manifest),))
        _save(root / "campaign.json", manifest)
    finally:
        budget.close()


def manifest_digest(manifest):
    return sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()


def make_gateway(manifest, ledger, label, *, wire_factory=httpx.AsyncHTTPTransport):
    raw = Path(manifest["model_config"]).read_bytes()
    if sha256(raw).hexdigest() != manifest["model_config_sha256"]:
        raise ValueError("Model configuration changed since preparation")
    config = ModelConfiguration.from_json(raw, preserve_output_limits=True)
    cap = manifest["max_output_tokens"]
    config = config.model_copy(update={"profiles": tuple(p.model_copy(update={
        "max_output_tokens": min(p.max_output_tokens or cap, cap)}) for p in config.profiles)})

    def transport(profile):
        return ModelTransport(ledger, lambda: label,
            inner=wire_factory(proxy=manifest["proxy"], trust_env=False, retries=0),
            total_output_parameter=total_output_parameter(profile.model), verify_usage=True, expected_model=profile.model,
            api_root=profile.base_url, request_kind="chat", output_ceiling=profile.max_output_tokens)

    environment = dict(os.environ)
    launcher = Path(manifest["launcher_config"])
    using_launcher_key = [p for p in config.profiles if p.api_key_ref == "env:FORGEPILOT_API_KEY"]
    if using_launcher_key and not environment.get("FORGEPILOT_API_KEY") and launcher.is_file():
        saved = read_config(launcher)
        endpoint = httpx.URL(saved["base_url"].rstrip("/"))
        if any(httpx.URL(p.base_url) != endpoint for p in using_launcher_key):
            raise ValueError("Saved credential belongs to a different model endpoint")
        environment["FORGEPILOT_API_KEY"] = read_configured_key(launcher, saved)
    return ModelGateway(config, transport_factory=transport, secret_resolver=SecretResolver(environment=environment))


async def run(args):
    root = args.campaign.resolve()
    attempt = str(uuid4())
    output = root / args.scenario / attempt
    if not root.is_dir():
        raise ValueError("Prepare the campaign first")
    output.mkdir(parents=True)
    result = {"scenario": args.scenario, "attempt": attempt, "status": "not_verified", "stage": "open_campaign"}
    path = output / "result.json"
    print(path, flush=True)

    def stage(name):
        result["stage"] = name
        _save(path, result)

    ledger = gateway = None
    stage("open_campaign")
    try:
        manifest = json.loads((root / "campaign.json").read_bytes())
        ledger = RequestBudget(root / "usage.sqlite", manifest["model_tokens"], reopen=True)
        digest, = ledger.db.execute("SELECT digest FROM manifest").fetchone()
        if digest != manifest_digest(manifest):
            raise ValueError("Campaign limits or parameters changed")
        stage("load_model_routes")
        gateway = make_gateway(manifest, ledger, attempt)
        if args.resume_bug:
            if args.scenario != "bug":
                raise ValueError("--resume-bug applies only to the bug scenario")
            from live_mission_resume import run_resume
            original = root / "bug" / str(args.resume_bug)
            if not (original / "before-ctest.xml").is_file():
                raise ValueError("A resume requires the original reproduction")
            outcome = await run_resume(gateway, output, original, stage=stage)
        elif args.scenario == "chat":
            from live_chat_acceptance import run_chat
            def transport():
                return McpBudgetTransport(ledger, manifest["mcp_requests"], attempt,
                    httpx.AsyncHTTPTransport(proxy=manifest["proxy"], trust_env=False, retries=0))
            outcome = await run_chat(gateway, output, stage, tool=manifest["mcp_tool"], transport_factory=transport,
                                     launcher=Path(manifest["launcher_config"]), server_id=manifest["mcp_server_id"])
        elif args.scenario == "bug":
            outcome = await run_mission(gateway, output, stage=stage)
        else:
            from live_feature_acceptance import run_feature
            outcome = await run_feature(gateway, output, stage)
        result["status"] = outcome["status"]
        if result["status"] == "passed":
            stage("complete")
        elif outcome.get("reason") or outcome.get("run_error") or outcome.get("error_code"):
            result["reason"] = outcome.get("reason") or outcome.get("run_error") or outcome["error_code"]
    except (KeyboardInterrupt, asyncio.CancelledError):
        result.update(status="not_verified", reason="interrupted")
    except Exception as exc:
        prerequisite = result["stage"] in ("open_campaign", "load_model_routes", "load_mcp_credential")
        unavailable = isinstance(exc, (TimeoutError, httpx.TransportError))
        result.update(status="not_verified" if prerequisite or unavailable else "failed",
                      reason=exc.code if isinstance(exc, ForgePilotError) else type(exc).__name__)
    finally:
        if ledger is not None:
            try:
                result["model_tokens_charged_or_reserved"] = ledger.snapshot()["charged_or_reserved"]
                result["mcp_requests_used"] = ledger.db.execute("SELECT count(*) FROM mcp_attempts").fetchone()[0]
                result["embedding_requests_used"] = 0
                stops = ledger.db.execute("SELECT reason FROM stops WHERE attempt=? ORDER BY rowid", (attempt,)).fetchall()
                if stops and result["status"] != "passed":
                    result.update(status="not_verified", reason=stops[-1][0])
            finally:
                ledger.close()
        _save(path, result)
        if gateway is not None:
            await gateway.aclose()
    return {"passed": 0, "failed": 1, "not_verified": 2}[result["status"]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", help="Print the three scenarios without accessing credentials or services")
    setup = commands.add_parser("prepare", help="Freeze the non-secret service parameters into a fresh directory")
    setup.add_argument("--campaign", type=Path, required=True)
    setup.add_argument("--model-config", type=Path, required=True)
    setup.add_argument("--launcher-config", type=Path, default=default_config_path(),
                       help="Local launcher configuration for saved credentials")
    setup.add_argument("--mcp-server-id", type=UUID, help="Select this saved Tavily configuration when multiple match")
    setup.add_argument("--model-tokens", type=int, required=True)
    setup.add_argument("--max-output-tokens", type=int, required=True)
    setup.add_argument("--mcp-requests", type=int, required=True, help="All HTTP attempts, including discovery")
    setup.add_argument("--mcp-tool", choices=("tavily-search", "tavily_search"), required=True)
    setup.add_argument("--embedding-requests", type=int, choices=[0], required=True, help="These paths disable RAG")
    network = setup.add_mutually_exclusive_group(required=True)
    network.add_argument("--direct", action="store_true")
    network.add_argument("--proxy", type=checked_proxy)
    live = commands.add_parser("run", help="Run one real-service scenario against an existing cumulative ledger")
    live.add_argument("--campaign", type=Path, required=True)
    live.add_argument("--scenario", choices=CRITERIA, required=True)
    live.add_argument("--resume-bug", type=UUID, help="Original bug attempt in this same campaign")
    args = parser.parse_args()
    if args.command == "plan":
        print(json.dumps({name: {"status": "not_verified", "stage": "not_started", "pass_if": checks}
                          for name, checks in CRITERIA.items()}, indent=2))
    elif args.command == "prepare":
        prepare(args)
    else:
        return asyncio.run(run(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
