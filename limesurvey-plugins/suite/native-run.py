#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Install the three suite ZIPs in a disposable LimeSurvey CE and run every native test of CRM, Feedback and CRM Desk.

  python3 native-run.py ~/Downloads/limesurvey7.16.0+261221.zip --engine mariadb --php /path/to/php8.3

The runner creates its own database and drops it afterwards. Database access: LCSUITE_MYSQL_DSN (default unix socket
/tmp/mysql.sock) or LCSUITE_PG_DSN (default 127.0.0.1:5432), LCSUITE_DB_USER (default: OS user), LCSUITE_DB_PASSWORD.
Browser: PLAYWRIGHT_MODULE and CHROMIUM_PATH.
"""
import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

SUITE = Path(__file__).resolve().parent
PLUGINS = SUITE.parent
ARCHIVES = {
    "809818bb64269691e209870c6e89feef35ef4ee9871fa9f70f4610d20a18a174": "6.15.12",
    "cf2df8f0269bfdf9aab10ee4da83b7e259ca3dc854da89ba570669f3c0d9985f": "7.11.0",
    "7f256fcc37f35a406688257d2ac6a370f94c4494a00706f54a504efcfea1f261": "7.16.0",
}
CONFIG = """<?php return ['components'=>[
 'db'=>['connectionString'=>getenv('LCSUITE_DSN'),'emulatePrepare'=>true,'username'=>getenv('LCSUITE_DB_USER'),
  'password'=>(string)getenv('LCSUITE_DB_PASSWORD'),'charset'=>getenv('LCSUITE_CHARSET'),'tablePrefix'=>'lcs_'],
 'session'=>['sessionName'=>'LS-LCSUITE-TEST','class'=>'application.core.web.DbHttpSession','connectionID'=>'db','sessionTableName'=>'{{sessions}}'],
 'urlManager'=>['urlFormat'=>'path','rules'=>[],'showScriptName'=>true]],
 'config'=>['debug'=>0,'debugsql'=>0,'RPCInterface'=>'json','updatable'=>false]];"""


def run(options, work):
    with options.archive.open("rb") as source:
        version = ARCHIVES[hashlib.file_digest(source, "sha256").hexdigest()]
    (work / "src").mkdir()
    if zipfile.is_zipfile(options.archive):
        with zipfile.ZipFile(options.archive) as package:
            package.extractall(work / "src")
    else:
        with tarfile.open(options.archive) as package:
            package.extractall(work / "src", filter="data")
    tree, = (work / "src").iterdir()
    for folder in ("tmp/runtime", "tmp/assets", "tmp/upload", "upload/plugins", "upload/surveys"):
        (tree / folder).mkdir(parents=True, exist_ok=True)
    (tree / "application/config/config.php").write_text(CONFIG)
    (tree / "application/config/security.php").write_text(
        f"<?php return ['encryptionnonce'=>'{secrets.token_hex(24)}','encryptionsecretboxkey'=>'{secrets.token_hex(32)}'];")
    templates = work / "templates"
    with zipfile.ZipFile(SUITE / "dist/LimeControlSurveys-0.1.0.zip") as package:
        package.extractall(templates)
    maildir = work / "maildir"
    for folder in ("cur", "new", "tmp"):
        (maildir / folder).mkdir(parents=True)

    postgres = options.engine == "postgres"
    server = os.environ.get("LCSUITE_PG_DSN", "pgsql:host=127.0.0.1;port=5432;") if postgres \
        else os.environ.get("LCSUITE_MYSQL_DSN", "mysql:unix_socket=/tmp/mysql.sock;")
    name, login, password = "lcsuite_test_" + secrets.token_hex(6), "suiteadmin", "Suite-" + secrets.token_hex(10)
    commands = work / "commands"  # Yii reads console commands from a single folder.
    commands.mkdir()
    for command in (PLUGINS / "limecontrol-crm-desk/tests/DeskfixtureCommand.php", PLUGINS / "limecontrol-feedback/tests/FeedbackprobeCommand.php"):
        (commands / command.name).write_bytes(command.read_bytes())
    env = {**os.environ, "LCSUITE_DSN": f"{server}dbname={name};", "LCSUITE_ADMIN_DSN": server + ("dbname=postgres;" if postgres else ""),
           "LCSUITE_DB_USER": os.environ.get("LCSUITE_DB_USER", getpass.getuser()), "LCSUITE_DB_PASSWORD": os.environ.get("LCSUITE_DB_PASSWORD", ""),
           "LCSUITE_CHARSET": "utf8" if postgres else "utf8mb4", "YII_CONSOLE_COMMANDS": str(commands),
           "LC_TEST_LOGIN": login, "LC_TEST_PASSWORD": password, "LC_CRM_TEST_USER": login, "LC_CRM_TEST_PASSWORD": password,
           "LCF_QA_USER": login, "LCF_QA_PASSWORD": password, "LCF_NATIVE_QA": "disposable", "LCF_SUITE_SECRET": secrets.token_hex(32),
           "LC_DESK_SYNTHETIC": "1", "LC_DESK_QA_MAILDIR": str(maildir), "LC_TEST_PHP": options.php}
    if env.get("CHROMIUM_PATH"):
        env.setdefault("CHROME_PATH", env["CHROMIUM_PATH"])
    sql = '$p=new PDO(getenv("LCSUITE_ADMIN_DSN"),getenv("LCSUITE_DB_USER"),getenv("LCSUITE_DB_PASSWORD"));$p->setAttribute(3,2);$p->exec($argv[1]." DATABASE ".$argv[2]);'
    console = [options.php, "-d", "memory_limit=768M", "application/commands/console.php"]

    def step(label, command, **kwargs):
        print("--", label, flush=True)
        return subprocess.run([str(part) for part in command], env=env, check=True, **kwargs)

    subprocess.run([options.php, "-r", sql, "CREATE", name], env=env, check=True)
    web = None
    try:
        step("install LimeSurvey " + version, [*console, "install", login, password, "Synthetic Admin", "admin@example.invalid"], cwd=tree, stdout=subprocess.DEVNULL)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            host = f"127.0.0.1:{probe.getsockname()[1]}"
        base = "http://" + host
        with (work / "web.log").open("w") as log:
            web = subprocess.Popen([options.php, "-d", "memory_limit=768M", "-S", host, "-t", str(tree)], cwd=tree, env=env, stdout=log, stderr=log)
        for _ in range(120):
            try:
                urllib.request.urlopen(base + "/index.php/admin", timeout=20).close()
                break
            except OSError:
                time.sleep(.25)
        else:
            raise RuntimeError("LimeSurvey did not start")
        step("install ZIPs", ["node", SUITE / "native-install.cjs", base, SUITE / "dist", "install"])
        step("feedback", ["python3", PLUGINS / "limecontrol-feedback/tests/native.py", "--tree", tree, "--base", base, "--templates", templates, "--php", options.php])
        step("crm", ["node", PLUGINS / "limecontrol-crm/tests/native-browser.cjs", base, templates / "crm-inquiry.lss", templates / "service-contact.lss", templates / "anonymous-service.lss"])
        (maildir / "new/1.synthetic").write_text(MAIL)
        found = step("desk fixture", [*console, "deskfixture"], cwd=tree, stdout=subprocess.PIPE, text=True).stdout
        ids = json.loads(re.search(r"^DESK (.+)$", found, re.M)[1])
        step("desk", ["node", PLUGINS / "limecontrol-crm-desk/tests/browser.cjs", base, ids["team"], ids["deal"], ids["case"], ids["task"], work / "offer.pdf"])
        step("desk IMAP", ["python3", PLUGINS / "limecontrol-crm-desk/tests/imap.py", tree, ids["team"]])
        step("update ZIPs", ["node", SUITE / "native-install.cjs", base, SUITE / "dist", "update"])
        print(f"PASSED LimeSurvey {version}, {options.engine}: CRM, Feedback and CRM Desk")
    except Exception:
        for log in (work / "web.log", *(tree / "tmp/runtime").glob("*.log")):
            if log.exists():
                print(f"[{log.name}]", *[line for line in log.read_text(errors="replace").splitlines() if "Accepted" not in line and "Closing" not in line][-12:], sep="\n")
        raise
    finally:
        if web:
            web.terminate()
            web.wait(timeout=30)
        subprocess.run([options.php, "-r", sql, "DROP", name], env=env, check=False)


MAIL = """Subject: Oferta testowa
From: qa@example.invalid
Message-ID: <synthetic-1@example.invalid>
MIME-Version: 1.0
Content-Type: text/plain; charset=UTF-8
Content-Transfer-Encoding: 8bit

Pracownia Żuraw: odbieramy
"""

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("archive", type=Path, help="official LimeSurvey CE archive: 6.15.12, 7.11.0 or 7.16.0")
    parser.add_argument("--engine", required=True, choices=["mariadb", "postgres"])
    parser.add_argument("--php", default="php")
    with tempfile.TemporaryDirectory(prefix="lcsuite-") as folder:
        run(parser.parse_args(), Path(folder))
