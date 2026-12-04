"""Deploy the Compliance Desk to Agent Runtime (Agent Platform), us-central1. Run from prototype/: python desk/deploy.py [--update ID]
Stages a clean folder (no .env of the project, so no keys travel), then runs `adk deploy agent_engine`.
Prints nothing secret: the console token stays in Secret Manager (sakshi-console-token) and is read at call time."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
PROJECT, REGION = "sakshi007", "us-central1"
SA = f"sakshi-desk@{PROJECT}.iam.gserviceaccount.com"
SERVER = "https://sakshi-7fawbkzplq-uc.a.run.app"

stage = Path(tempfile.mkdtemp()) / "compliance_desk"
stage.mkdir()
for name in ("agent.py", "tools.py"):
    shutil.copy(HERE / name, stage / name)
(stage / "__init__.py").write_text("from . import agent\n")
(stage / "requirements.txt").write_text("google-adk==2.15.1\ngoogle-genai==2.34.0\ngoogle-cloud-firestore==2.34.1\n"
                                         "google-cloud-secret-manager\nhttpx==0.29.0\n")
(stage / ".env").write_text(f"GOOGLE_GENAI_USE_ENTERPRISE=TRUE\nSAKSHI_STORE=firestore\nSAKSHI_PROJECT_ID={PROJECT}\nSAKSHI_SERVER_URL={SERVER}\n"
                            f"DESK_TOKEN_SECRET=sakshi-console-token\nGOOGLE_CLOUD_LOCATION=us-central1\n")
(stage / ".agent_engine_config.json").write_text(json.dumps({"min_instances": 0, "max_instances": 2, "resource_limits": {"cpu": "1", "memory": "1Gi"}}))
cmd = [str(Path(sys.executable).with_name("adk.exe")), "deploy", "agent_engine", "--project", PROJECT, "--region", REGION,
       "--display_name", "Sakshi Compliance Desk", "--description", "Reviews held sales for a compliance officer; release needs confirmation",
       "--service_account", SA, "--extra_packages", str(HERE.parent / "store.py")]
if "--update" in sys.argv:
    cmd += ["--agent_engine_id", sys.argv[sys.argv.index("--update") + 1]]
cmd.append(str(stage))
print(" ".join(cmd))
sys.exit(subprocess.call(cmd))
