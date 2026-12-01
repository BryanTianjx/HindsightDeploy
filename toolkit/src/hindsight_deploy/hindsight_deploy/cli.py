"""Hindsight Deploy CLI - Python-first deployment toolkit.

Hindsight External Deployment & Operations Toolkit
=================================================

Python CLI driven Hindsight External deployment and lifecycle management.

Usage:
    hindsight-deploy check
    hindsight-deploy status
    hindsight-deploy health
    hindsight-deploy backup
    hindsight-deploy validate
    hindsight-deploy banks-list
    hindsight-deploy banks-init BANK_ID PURPOSE
    hindsight-deploy banks-validate BANK_ID
    hindsight-deploy banks-permissions BANK_ID read,write
    hindsight-deploy mcp-capabilities
    hindsight-deploy provision
"""
# 包版本单一来源：pyproject.toml（经 __init__._resolve_version()）。
# 不再在此处硬编码，避免与 pyproject 漂移（审计 7.2）。

import json
import os
import shutil
from pathlib import Path

import typer

from .app import get_compose_file, get_project_name, settings

app = typer.Typer(help="Hindsight External Deployment & Operations Toolkit")

@app.callback()
def main(
    mode: str = typer.Option("basic", help="Deployment profile: basic or production"),
) -> None:
    """Select the deployment profile before executing a command."""
    if mode not in {"basic", "production"}:
        raise typer.BadParameter("mode must be basic or production")
    settings.mode = mode
    if mode == "production":
        settings.api_url = "http://127.0.0.1:8889"
        settings.api_port = 8889
        settings.control_port = 9998
    else:
        settings.api_url = "http://127.0.0.1:8888"
        settings.api_port = 8888
        settings.control_port = 9999



# ──────────────────────────────────────────────────────────────────────
# helpers
# ──────────────────────────────────────────────────────────────────────

def _client():
    """Build an API client pointed at the configured API URL."""
    from .memory.api_client import DEFAULT_API_URL, HindsightClient

    url = settings.api_url or DEFAULT_API_URL
    return HindsightClient(base_url=url, timeout=float(settings.timeout or 120))


def _llm_settings() -> dict:
    """Read the LLM provider configuration from the deployment's .env.

    The health check must probe the provider the deployment actually uses,
    not a hard-coded default, so read the same .env the Compose file uses.
    """
    compose_file, _ = _compose_context()
    env_file = compose_file.parent / ".env"
    from .app import load_env_file

    env = load_env_file(env_file)
    return {
        "base_url": env.get("HINDSIGHT_API_LLM_BASE_URL", ""),
        "api_key": env.get("HINDSIGHT_API_LLM_API_KEY", ""),
        "model": env.get("HINDSIGHT_API_LLM_MODEL", ""),
    }


def _compose_context() -> tuple:
    """Return (compose_file, project_name) for the active mode."""
    return get_compose_file(settings.mode), get_project_name(settings.mode)


def _backup_context(mode: str | None = None) -> tuple:
    """Return (compose_file, project_name, env_file) for a backup command.

    The backup/restore commands all resolve their container through the
    compose project, so every one of them needs the same triple.
    """
    mode = mode or settings.mode
    compose_file = get_compose_file(mode)
    project_name = get_project_name(mode)
    return compose_file, project_name, compose_file.parent / ".env"


# ──────────────────────────────────────────────────────────────────────
# infrastructure commands
# ──────────────────────────────────────────────────────────────────────

@app.command()
def check():
    """检查环境和前置条件。"""
    from .infrastructure.command import (
        compose_config_cmd,
        run_cmd,
    )

    compose_file, project_name = _compose_context()
    typer.echo("🔍 正在执行环境检查...")

    ok = True

    # Python version
    import sys
    py_ok = sys.version_info >= (3, 12)
    typer.echo(f"  {'✓' if py_ok else '✗'} Python {sys.version.split()[0]}")
    ok = ok and py_ok

    # Docker daemon
    r = run_cmd(["docker", "info", "--format", "{{.ServerVersion}}"], check=False, timeout=30)
    docker_ok = r.returncode == 0
    typer.echo(f"  {'✓' if docker_ok else '✗'} Docker daemon reachable"
               + (f" (v{r.stdout.strip()})" if docker_ok else ""))
    ok = ok and docker_ok

    # Docker Compose V2
    r = run_cmd(["docker", "compose", "version"], check=False, timeout=30)
    compose_ok = r.returncode == 0
    typer.echo(f"  {'✓' if compose_ok else '✗'} Docker Compose V2"
               + (f" ({r.stdout.strip()})" if compose_ok else " NOT AVAILABLE"))
    ok = ok and compose_ok

    # Disk space
    r = run_cmd(["df", "-h", "/"], check=False, timeout=30)
    if r.returncode == 0:
        lines = r.stdout.strip().splitlines()
        if len(lines) > 1:
            usage = lines[1].split()[4] if len(lines[1].split()) > 4 else "?"
            typer.echo(f"  ✓ Disk usage: {usage}")

    # Compose file present and valid
    if compose_file.exists():
        typer.echo(f"  ✓ Compose file: {compose_file}")
        try:
            r = compose_config_cmd(compose_file=compose_file, project_name=project_name)
            ok_here = r.returncode == 0
        except FileNotFoundError as exc:
            # fail closed: .env missing (compose env_file resolves literally)
            typer.echo(f"  ✗ {exc}")
            ok_here = False
        typer.echo(f"  {'✓' if ok_here else '✗'} Compose file syntax")
        ok = ok and ok_here
    else:
        typer.echo(f"  ✗ Compose file missing: {compose_file}")
        ok = False

    # Port conflicts
    from .infrastructure.command import port_in_use_cmd
    for port in (settings.api_port, settings.control_port):
        if port_in_use_cmd(port):
            typer.echo(f"  ✓ Port {port} in use (service running)")
        else:
            typer.echo(f"  · Port {port} free")

    typer.echo("✅ 环境检查完成" if ok else "⚠️ 环境检查发现问题")
    raise typer.Exit(0 if ok else 1)


@app.command()
def status():
    """检查服务状态。"""
    from .infrastructure.command import compose_ps_cmd

    compose_file, project_name = _compose_context()
    typer.echo("📊 当前服务状态")
    typer.echo(f"  - Docker 项目: {project_name}")
    typer.echo(f"  - 模式: {settings.mode}")
    typer.echo(f"  - API: http://localhost:{settings.api_port}")
    typer.echo(f"  - Control Plane: http://localhost:{settings.control_port}")
    typer.echo(f"  - Compose 文件: {compose_file}")

    r = compose_ps_cmd(compose_file=compose_file, project_name=project_name)
    if r.returncode == 0 and r.stdout.strip():
        typer.echo("")
        typer.echo(r.stdout.rstrip())


@app.command()
def health(
    check_llm: bool = typer.Option(False, help="额外探测 LLM 推理链路（真实调用）"),
    evidence: bool = typer.Option(False, help="写出健康检查证据文件"),
) -> None:
    """健康检查：容器、API、数据库、版本（可选 LLM 推理链路）。

    不再只统计"运行中的容器"：按 Compose 服务清单逐个核对每个必需服务，
    并分别报告启动状态、健康状态与依赖状态；缺失 / 停止 / unhealthy 的
    服务都会给出明确失败原因。
    """
    from .ops.health import HealthMonitor

    typer.echo("⏳ 正在进行健康检查...")
    monitor = HealthMonitor(settings.mode)
    llm = _llm_settings() if check_llm else {}
    report = monitor.run(check_llm=check_llm,
                         llm_base_url=llm.get("base_url"),
                         llm_api_key=llm.get("api_key"),
                         llm_model=llm.get("model"))

    for check in report.checks:
        typer.echo(f"  {'✓' if check.ok else '✗'} {check.name}: {check.detail}")

    typer.echo("✅ 健康检查通过" if report.healthy else "⚠️ 健康检查未通过")
    if evidence:
        from .ops.evidence import Evidence
        record = Evidence().build("health", "passed" if report.healthy else "failed",
                                  mode=settings.mode, **report.to_dict())
        path = Evidence().write(record)
        typer.echo(f"  证据: {path}")
    raise typer.Exit(0 if report.healthy else 1)


@app.command()
def backup(
    output: Path = typer.Option(None, "--output", help="备份输出目录"),
    label: str = typer.Option(None, "--label", help="备份标签（默认用时间戳）"),
) -> None:
    """执行备份（上游管理接口优先 + SHA-256 + manifest）。

    不再硬编码容器名与 PostgreSQL 安装目录：容器在运行时解析，dump 优先走
    `hindsight-admin backup`（与内部布局无关），pg_dump 仅作回退。
    """
    from .ops.backup import BackupManager

    compose_file, project_name = _compose_context()
    env_file = compose_file.parent / ".env"
    manager = BackupManager(
        output_dir=output or settings.backup_dir,
        mode=settings.mode,
        compose_file=compose_file,
        env_file=env_file,
        project_name=project_name,
    )
    typer.echo("💾 执行备份...")
    try:
        artifact = manager.create(label=label)
    except (RuntimeError, OSError) as exc:
        typer.echo(f"✗ 备份失败: {exc}")
        raise typer.Exit(1) from exc
    typer.echo(f"  ✓ 备份文件: {artifact.artifact}")
    typer.echo(f"  ✓ SHA-256: {artifact.checksum}")
    typer.echo(f"  ✓ 方法: {artifact.manifest.get('backup_method')}")
    typer.echo(f"  ✓ 存储位置: {artifact.directory}")


# ──────────────────────────────────────────────────────────────────────
# backup / restore family
# ──────────────────────────────────────────────────────────────────────

@app.command("backup-list")
def backup_list(
    output: Path = typer.Option(None, "--output", help="备份目录"),
) -> None:
    """列出所有备份（新 → 旧）。"""
    from .ops.backup import BackupManager

    compose_file, project_name, env_file = _backup_context()
    manager = BackupManager(output_dir=output or settings.backup_dir,
                            mode=settings.mode, compose_file=compose_file,
                            env_file=env_file, project_name=project_name)
    backups = manager.list_backups()
    for problem in manager.problems():
        typer.echo(f"  ⚠ 跳过 {problem['directory']}: {problem['reason']}")
    if not backups:
        typer.echo("没有找到备份。")
        return
    typer.echo(f"备份 ({len(backups)}):")
    for item in backups:
        verified = "✓已验证恢复" if item.manifest.get("restore_verified") else "未验证恢复"
        typer.echo(f"  - {item.directory}")
        typer.echo(f"      size={item.artifact.stat().st_size if item.artifact.exists() else 0} "
                   f"sha256={(item.checksum or '-')[:16]}… {verified}")


@app.command("backup-inspect")
def backup_inspect(
    target: Path = typer.Argument(..., help="备份目录或文件"),
) -> None:
    """查看备份详情（manifest + 校验和）。"""
    from .ops.backup import BackupError, BackupManager

    compose_file, project_name, env_file = _backup_context()
    manager = BackupManager(mode=settings.mode, compose_file=compose_file,
                            env_file=env_file, project_name=project_name)
    try:
        info = manager.inspect(target)
    except (BackupError, FileNotFoundError, OSError) as exc:
        typer.echo(f"✗ {exc}")
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(info, indent=2, ensure_ascii=False))


@app.command("backup-verify")
def backup_verify(
    target: Path = typer.Argument(..., help="备份目录或文件"),
) -> None:
    """校验备份完整性（SHA-256 + manifest）。"""
    from .ops.restore import RestoreManager

    compose_file, project_name, env_file = _backup_context()
    manager = RestoreManager(settings.mode, compose_file=compose_file,
                              env_file=env_file, project_name=project_name)
    try:
        result = manager.verify(target)
    except Exception as exc:  # noqa: BLE001 - report any failure verbatim
        typer.echo(f"✗ 校验失败: {exc}")
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result, indent=2, ensure_ascii=False))
    if not result.get("checksum_ok"):
        raise typer.Exit(1)


@app.command("backup-restore")
def backup_restore(
    target: Path = typer.Argument(..., help="备份目录或文件"),
    yes: bool = typer.Option(False, "--yes", help="跳过确认（会清空目标数据）"),
    container: str = typer.Option(None, "--container", help="目标容器（默认按模式解析）"),
) -> None:
    """恢复备份到目标实例（破坏性：先清空现有数据）。

    校验不通过的备份一律拒绝恢复；恢复前自动执行数据库迁移。
    """
    from .ops.restore import RestoreError, RestoreManager

    compose_file, project_name, env_file = _backup_context()
    manager = RestoreManager(settings.mode, compose_file=compose_file,
                              env_file=env_file, project_name=project_name)
    if not yes:
        typer.confirm(
            f"恢复 {target} 会删除目标实例中的全部现有数据。继续？", abort=True
        )
    try:
        # The CLI confirmation IS the authorisation: the manager still runs
        # the full preflight gate and refuses an unusable backup.
        result = manager.restore(target, container=container, yes=True, authorized=True)
    except RestoreError as exc:
        typer.echo(f"✗ 恢复失败: {exc}")
        raise typer.Exit(1) from exc
    typer.echo("✓ 恢复完成")
    typer.echo(json.dumps(result, indent=2, ensure_ascii=False))


@app.command("backup-drill")
def backup_drill(
    target: Path = typer.Argument(..., help="备份目录或文件"),
    container: str = typer.Option("hindsight-restore-drill", "--container", help="演练容器名"),
    keep: bool = typer.Option(False, "--keep", help="保留演练容器（调试用）"),
) -> None:
    """恢复演练：在一次性容器中恢复并查询，证明备份真的可恢复。

    不触碰生产实例；产出可验证的恢复证据并回写 manifest 的 restore_verified。
    """
    from .ops.restore import RestoreError, RestoreManager

    compose_file, project_name, env_file = _backup_context()
    manager = RestoreManager(settings.mode, compose_file=compose_file,
                              env_file=env_file, project_name=project_name)
    typer.echo("🔬 开始恢复演练（一次性容器，不影响生产实例）...")
    try:
        report = manager.drill(target, container_name=container, keep=keep)
    except RestoreError as exc:
        typer.echo(f"✗ 演练失败: {exc}")
        raise typer.Exit(1) from exc
    path = manager.write_report(report, target)
    typer.echo(json.dumps(report, indent=2, ensure_ascii=False))
    typer.echo(f"  证据: {path}")
    if not report.get("restore_verified"):
        raise typer.Exit(1)


@app.command("backup-retention")
def backup_retention(
    keep: int = typer.Option(5, "--keep", help="保留最新备份数量"),
    output: Path = typer.Option(None, "--output", help="备份目录"),
    apply: bool = typer.Option(False, "--apply", help="真正删除（默认只报告）"),
) -> None:
    """备份保留策略：只保留最新 N 个。默认仅报告，不删除。

    已通过恢复验证的备份（manifest.restore_verified=true）受保护，永不删除。
    """
    from .ops.backup import BackupManager

    compose_file, project_name, env_file = _backup_context()
    manager = BackupManager(output_dir=output or settings.backup_dir,
                            mode=settings.mode, compose_file=compose_file,
                            env_file=env_file, project_name=project_name)
    plan = manager.retention_plan(keep)
    if not apply:
        typer.echo(f"共 {plan['total']} 个备份；保留最新 {keep} 个将删除 "
                   f"{len(plan['removable'])} 个：")
        for item in plan["removable"]:
            typer.echo(f"  - {item.directory}")
        if plan["protected"]:
            typer.echo(f"受保护（已验证恢复，不会删除）{len(plan['protected'])} 个：")
            for item in plan["protected"]:
                typer.echo(f"  - {item.directory}")
        typer.echo("（未删除；加 --apply 执行）")
        return
    result = manager.apply_retention(keep)
    typer.echo(f"✓ 保留 {result['kept']} 个，删除 {len(result['removed'])} 个")
    for path in result["removed"]:
        typer.echo(f"  - {path}")
    for path in result.get("protected", []):
        typer.echo(f"  受保护（已验证恢复）: {path}")


@app.command("backup-export")
def backup_export(
    target: Path = typer.Argument(..., help="备份目录或文件"),
    destination: Path = typer.Argument(..., help="导出目标目录"),
) -> None:
    """导出备份（含 artifact + sha256 + manifest）到指定位置。"""
    from .ops.backup import BackupManager

    compose_file, project_name, env_file = _backup_context()
    manager = BackupManager(mode=settings.mode, compose_file=compose_file,
                            env_file=env_file, project_name=project_name)
    try:
        path = manager.export(destination, target)
    except (FileNotFoundError, OSError) as exc:
        typer.echo(f"✗ 导出失败: {exc}")
        raise typer.Exit(1) from exc
    typer.echo(f"✓ 已导出到 {path.parent}")


@app.command()
def audit(
    verify: bool = typer.Option(False, "--verify", help="校验审计日志哈希链"),
) -> None:
    """查看（或校验）本地审计日志。"""
    from .ops.audit import AuditLog

    log = AuditLog()
    if verify:
        result = log.verify()
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))
        raise typer.Exit(0 if result.get("valid") else 1)
    entries = log.entries()
    if not entries:
        typer.echo("审计日志为空。")
        return
    typer.echo(f"审计日志 ({len(entries)} 条):")
    for entry in entries[-20:]:
        detail = {k: v for k, v in entry.items()
                  if k not in {"timestamp", "action", "entry_hash", "previous_hash"}}
        typer.echo(f"  {entry['timestamp']}  {entry['action']}"
                   + (f"  {json.dumps(detail, ensure_ascii=False, default=str)}" if detail else ""))


@app.command()
def upgrade(
    image_tag: str = typer.Option(..., "--tag", help="目标 Hindsight 镜像 tag"),
    mode: str = typer.Option(None, "--mode", help="basic 或 production"),
    apply: bool = typer.Option(False, "--apply", help="真正写入 .env（默认只报告）"),
    skip_backup: bool = typer.Option(False, "--skip-backup", help="跳过备份门禁（不建议）"),
) -> None:
    """升级准备：备份门禁 + 迁移检查 + 写回 .env 的镜像 tag。

    默认只报告将要做什么；加 --apply 才修改 .env（修改前自动备份）。
    """
    from .ops.backup import BackupManager
    from .ops.evidence import Evidence

    mode = mode or settings.mode
    # The compose file and project must follow the TARGET mode, not the
    # session mode: `upgrade --mode production` in a basic session must
    # resolve the production stack, not the basic one.
    compose_file = get_compose_file(mode)
    project_name = get_project_name(mode)
    env_file = compose_file.parent / ".env"
    if not env_file.is_file():
        typer.echo(f"✗ 缺少 {env_file}")
        raise typer.Exit(1)

    typer.echo(f"==> 升级准备: {image_tag} (mode={mode})")

    # 1. backup gate
    if not skip_backup:
        manager = BackupManager(output_dir=settings.backup_dir, mode=mode,
                                compose_file=compose_file, env_file=env_file,
                                project_name=project_name)
        try:
            artifact = manager.create(label=f"pre-upgrade-{image_tag}")
        except (RuntimeError, OSError) as exc:
            typer.echo(f"✗ 升级前备份失败，已中止: {exc}")
            raise typer.Exit(1) from exc
        typer.echo(f"  ✓ 升级前备份: {artifact.artifact}")
    else:
        typer.echo("  ⚠ 跳过备份门禁 (--skip-backup)")

    # 2. current tag
    current = ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("HINDSIGHT_IMAGE_TAG="):
            current = line.split("=", 1)[1].strip()
    typer.echo(f"  当前 tag: {current or '(未设置)'} → 目标: {image_tag}")

    # 3. write
    if not apply:
        typer.echo("  (未写入；加 --apply 执行)")
    else:
        backup = env_file.with_name(env_file.name + ".pre-upgrade.bak")
        shutil.copy2(env_file, backup)
        os.chmod(backup, 0o600)
        lines = []
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("HINDSIGHT_IMAGE_TAG="):
                lines.append(f"HINDSIGHT_IMAGE_TAG={image_tag}")
            else:
                lines.append(line)
        env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(env_file, 0o600)
        typer.echo(f"  ✓ 已更新 {env_file}（备份: {backup}）")
        typer.echo(f"  下一步: ./deploy/scripts/deploy.sh --mode {mode} --upgrade --verify")

    record = Evidence().build("upgrade", "prepared", mode=mode, from_tag=current,
                              to_tag=image_tag, applied=apply)
    typer.echo(f"  证据: {Evidence().write(record)}")


@app.command()
def web(
    open_browser: bool = typer.Option(False, "--open", help="打印可点击的完整 URL"),
) -> None:
    """显示 Hindsight 自带的 Web 管理界面入口（Control Plane）。

    本项目不开发自己的 Web UI：直接使用上游 Hindsight Control Plane
    （Next.js 应用），它覆盖 Bank 管理、记忆/观察/实体浏览、文档、Pages、
    Webhooks、审计日志、LLM 追踪与 Recall Analyzer 等全部运维界面。
    """
    control_port = settings.control_port
    url = f"http://127.0.0.1:{control_port}"
    typer.echo("Hindsight Web 管理界面（上游 Control Plane）")
    typer.echo(f"  URL      : {url}")
    typer.echo(f"  登录     : {url}/login")
    typer.echo(f"  面板     : {url}/dashboard")
    typer.echo("")
    typer.echo("  访问控制 : 需在 .env 设置 HINDSIGHT_CP_ACCESS_KEY，登录页输入该密钥")
    typer.echo("  绑定     : Control Plane 端口仅绑定 127.0.0.1")
    typer.echo("  覆盖范围 : Bank 配置/别名、记忆与观察、实体、文档、Pages、")
    typer.echo("             Webhooks、Audit Logs、LLM Requests、Recall Analyzer、Reflect")
    if open_browser:
        typer.echo("")
        typer.echo(f"  在浏览器打开: {url}/login")


@app.command()
def validate(
    target: str = typer.Option("hermes", help="目标客户端: hermes, cursor, codex, mcp, all"),
    api_url: str = typer.Option(None, "--api-url", help="Hindsight API URL（默认按部署模式）"),
    bank_id: str = typer.Option(None, "--bank", help="用于测试的 Bank ID"),
    write_probe: bool = typer.Option(False, "--write-probe",
                                     help="写入一条带 hindsight-deploy-probe 标签的探针记忆（会修改目标 Bank）"),
    cleanup_probes: bool = typer.Option(False, "--cleanup-probes",
                                        help="清理目标 Bank 中带 hindsight-deploy-probe 标签的探针记忆（软删除）"),
    skip_write_test: bool = typer.Option(False, "--skip-write-test",
                                          help="[兼容别名] 跳过写入探测（默认即为只读）"),
):
    """验证客户端接入。

    按目标客户端真正区分：读取该客户端自己的配置面（Hermes 的
    config.json / Cursor 的 mcp.json / Codex 的 config.toml），再跑完整链路
    Config → API Health → MCP Handshake → Tool Discovery → Bank Access →
    Recall → Probe（CLI-01）。

    默认 **只读**：不会向任何 Bank 写入探针记忆。写入探测必须显式加
    ``--write-probe``，并可用 ``--cleanup-probes`` 回收（软删除，可恢复）。
    """
    from .clients import available_targets, validate_client
    from .clients.validation import ProbeMode
    from .memory.api_client import HindsightAPIError

    if write_probe and cleanup_probes:
        typer.echo("✗ --write-probe 与 --cleanup-probes 不能同时使用")
        raise typer.Exit(2)
    if write_probe:
        mode = ProbeMode.WRITE
    elif cleanup_probes:
        mode = ProbeMode.CLEANUP
    else:
        mode = ProbeMode.READ_ONLY
    if skip_write_test and mode is ProbeMode.WRITE:
        # The legacy flag always means "do not write the probe", so it wins
        # over an explicit write request. It does not disable cleanup,
        # which is a different operation.
        typer.echo("  (--skip-write-test 已启用：探针模式降级为 read-only)")
        mode = ProbeMode.READ_ONLY

    api_url = api_url or settings.api_url
    targets = available_targets() if target == "all" else [target.strip().lower()]
    unknown = [t for t in targets if t not in available_targets()]
    if unknown:
        typer.echo(f"✗ 未知客户端: {', '.join(unknown)}（可用: {', '.join(available_targets())}）")
        raise typer.Exit(2)

    typer.echo(f"🔐 验证 {target} 接入（API: {api_url}）...")
    typer.echo(f"   探针模式: {mode.value}"
               + ("（不写入任何数据）" if mode is ProbeMode.READ_ONLY else ""))
    all_ok = True
    reports = []
    for name in targets:
        typer.echo(f"\n── {name} ──")
        try:
            result = validate_client(name, api_url, bank_id=bank_id,
                                     probe_mode=mode)
        except HindsightAPIError as exc:
            typer.echo(f"  ✗ 初始化失败: {exc}")
            all_ok = False
            continue
        for stage in result.stages:
            typer.echo(f"  {'✓' if stage.ok else '✗'} {stage.name}: {stage.detail}")
        reports.append(result.to_dict())
        all_ok = all_ok and result.ok

    typer.echo("\n✅ 验证通过" if all_ok else "\n⚠️ 验证未完全通过")
    raise typer.Exit(0 if all_ok else 1)


@app.command("client-targets")
def client_targets() -> None:
    """列出各客户端的配置面与当前状态（不修改任何文件）。"""
    from .clients import available_targets, get_adapter

    for name in available_targets():
        typer.echo(f"── {name} ──")
        try:
            adapter = get_adapter(name)
        except Exception as exc:  # noqa: BLE001
            typer.echo(f"  ✗ {exc}")
            continue
        for target in adapter.targets():
            state = "✓存在" if target.exists else "·缺失"
            writable = "可写" if target.writable else "只读"
            typer.echo(f"  {state} {writable}  {target.path}")
        report = adapter.verify()
        typer.echo(f"  状态: {'✓ 已接入' if report.get('ok') else '· 未接入'}"
                   + (f" ({report.get('error')})" if report.get("error") else ""))


@app.command("client-configure")
def client_configure(
    target: str = typer.Argument(..., help="客户端: hermes, cursor, codex"),
    api_url: str = typer.Option(None, "--api-url", help="Hindsight API URL"),
    bank_id: str = typer.Option(None, "--bank", help="Bank ID（Hermes 支持）"),
    dry_run: bool = typer.Option(False, "--dry-run", help="只报告将要做什么，不写文件"),
) -> None:
    """把客户端指向本 Hindsight 部署（修改前自动备份 .bak）。"""
    from .clients import get_adapter

    api_url = api_url or settings.api_url
    try:
        adapter = get_adapter(target, api_url)
    except ValueError as exc:
        typer.echo(f"✗ {exc}")
        raise typer.Exit(2) from exc

    if dry_run:
        typer.echo("将要修改（--dry-run，未写入）:")
        for path in adapter.targets():
            typer.echo(f"  - {path.path}")
        return

    try:
        result = adapter.configure(api_url, bank_id=bank_id)
    except (OSError, ValueError) as exc:
        typer.echo(f"✗ 配置失败: {exc}")
        raise typer.Exit(1) from exc
    typer.echo("✓ 配置完成:")
    for path in result.get("changed", []):
        typer.echo(f"  - {path}")
    for path in result.get("backups", []):
        typer.echo(f"  备份: {path}")


# ──────────────────────────────────────────────────────────────────────
# bank commands
# ──────────────────────────────────────────────────────────────────────

@app.command()
def banks_list():
    """列出所有 Memory Banks（服务端实际存在的）。"""
    from .memory.api_client import HindsightAPIError

    try:
        client = _client()
        banks = client.list_banks()
    except HindsightAPIError as exc:
        typer.echo(f"✗ 无法读取 Bank 列表: {exc}")
        raise typer.Exit(1) from exc

    if not banks:
        typer.echo("服务端没有任何 Bank。")
        return
    typer.echo(f"服务端 Memory Banks ({len(banks)}):")
    for b in banks:
        typer.echo(
            f"  - {b.get('bank_id')}: {b.get('fact_count', 0)} 条事实"
            + (f" | mission={b.get('mission')}" if b.get("mission") else "")
        )


@app.command()
def banks_init(
    bank_id: str = typer.Argument(..., help="Bank ID to initialize"),
    purpose: str = typer.Argument(..., help="Bank purpose/description"),
) -> None:
    """初始化 (注册) 一个新的 Memory Bank（幂等）。"""
    from .memory.api_client import HindsightAPIError

    try:
        client = _client()
        if client.bank_exists(bank_id):
            typer.echo(f"✓ Bank 已存在: {bank_id}")
            return
        client.create_bank(bank_id, purpose)
        typer.echo(f"✓ Bank initialized: {bank_id} ({purpose})")
    except HindsightAPIError as exc:
        typer.echo(f"✗ Bank 初始化失败: {exc}")
        raise typer.Exit(1) from exc


@app.command()
def banks_validate(
    bank_id: str = typer.Argument(..., help="Bank ID to validate"),
) -> None:
    """验证 Memory Bank 在服务端存在且可读。"""
    from .memory.api_client import HindsightAPIError

    try:
        client = _client()
        if not client.bank_exists(bank_id):
            typer.echo(f"❌ Bank {bank_id} 不存在于服务端")
            raise typer.Exit(1)
        count = client.count_memories(bank_id)
        typer.echo(f"✓ Bank {bank_id} 有效（{count} 条事实）")
    except HindsightAPIError as exc:
        typer.echo(f"❌ Bank {bank_id} 校验失败: {exc}")
        raise typer.Exit(1) from exc


@app.command()
def banks_permissions(
    bank_id: str = typer.Argument(..., help="Bank ID to check"),
    actions: str = typer.Argument("", help="逗号分隔的操作列表 (例如 read,write)"),
) -> None:
    """检查 Memory Bank 权限（通过实际读写探测）。"""
    from .memory.api_client import HindsightAPIError

    if not actions:
        typer.echo("Please specify comma-separated actions (e.g. read,write)")
        raise typer.Exit(1)

    action_list = [a.strip() for a in actions.split(",") if a.strip()]
    try:
        client = _client()
    except HindsightAPIError as exc:
        typer.echo(f"✗ 无法连接服务端: {exc}")
        raise typer.Exit(1) from exc

    typer.echo(f"Permissions for bank {bank_id}:")
    for action in action_list:
        granted = False
        detail = ""
        try:
            if action == "read":
                client.count_memories(bank_id)
                granted = True
                detail = "readable"
            elif action == "write":
                # Honest semantics: bank_exists proves only that the write
                # *path* is routable (the bank is registered), NOT that this
                # client is authorized to write. A true authorization probe
                # would write a marker and clean it up; the API offers no
                # per-id delete, so we do not write here. Renamed in the
                # message to avoid presenting a false grant (CLI-03).
                exists = client.bank_exists(bank_id)
                granted = exists
                detail = (
                    "write path available (bank registered) — NOT an authorization proof"
                    if exists else "bank missing (write path unavailable)"
                )
            else:
                detail = "unknown action"
        except HindsightAPIError as exc:
            detail = str(exc)[:120]
        typer.echo(f"  {'✓' if granted else '❌'} {action} — {detail}")


@app.command()
def mcp_capabilities(
    bank_ids: str = typer.Argument(
        "",
        help="逗号分隔的 Bank ID 列表 (默认: 所有已配置)",
    ),
) -> None:
    """构建 MCP 能力广告。"""
    from .memory.api_client import HindsightAPIError

    ids = [b.strip() for b in bank_ids.split(",") if b.strip()]
    if not ids:
        try:
            ids = _client().bank_ids()
        except HindsightAPIError as exc:
            typer.echo(f"✗ 无法读取 Bank 列表: {exc}")
            ids = []

    capabilities = {
        "remember": {"banks": ids, "requires_auth": True},
        "recall": {"banks": ids, "requires_auth": True},
        "list_banks": {"banks": [], "requires_auth": False},
    }
    typer.echo("MCP Capabilities:")
    for capability, spec in capabilities.items():
        banks_str = ", ".join(spec["banks"]) if spec["banks"] else "all"
        auth = "requires auth" if spec["requires_auth"] else "no auth"
        typer.echo(f"  {capability}: banks={banks_str}, {auth}")


# ──────────────────────────────────────────────────────────────────────
# provisioning
# ──────────────────────────────────────────────────────────────────────

@app.command()
def provision(
    seed: bool = typer.Option(True, help="导入初始模板 (idempotent)"),
    dry_run: bool = typer.Option(False, help="只报告将要做什么，不改动服务端"),
) -> None:
    """按 manifest 创建/校验 Bank 并导入初始模板（幂等）。

    统一走 lifecycle（JSON Schema 校验 + 异步 Seed 状态跟踪 + Drift），
    不再使用旧 provisioner 的简化状态模型（MEM-01/02）。
    """
    from .memory.api_client import HindsightAPIError
    from .memory.lifecycle import ManifestError, load_manifests, provision as run_provision

    try:
        banks = load_manifests()
    except ManifestError as exc:
        typer.echo(f"✗ Manifest 校验失败: {exc}")
        raise typer.Exit(1) from exc
    if not banks:
        typer.echo("✗ manifest 为空: 未找到 memory-bank/*/manifest.json")
        raise typer.Exit(1)

    typer.echo(f"📋 Manifest 声明 {len(banks)} 个 Bank:")
    for b in banks:
        typer.echo(f"  - {b.bank_id} ({b.purpose})")

    if dry_run:
        typer.echo("\n--dry-run: 不做任何改动")
        try:
            client = _client()
            existing = set(client.bank_ids())
            for b in banks:
                action = "create" if b.bank_id not in existing else "keep"
                typer.echo(f"  {action:6} {b.bank_id}")
        except HindsightAPIError as exc:
            typer.echo(f"  ✗ 服务端不可达: {exc}")
            raise typer.Exit(1) from exc
        return

    try:
        client = _client()
        report = run_provision(client, banks, do_seed=seed)
    except HindsightAPIError as exc:
        typer.echo(f"✗ Provisioning 失败: {exc}")
        raise typer.Exit(1) from exc

    data = report.to_dict()
    summary = data["summary"]
    typer.echo("\n📊 Provision 报告:")
    typer.echo(f"  创建: {summary['created'] or '无'}")
    typer.echo(f"  已存在: {summary['existing'] or '无'}")
    typer.echo(f"  已初始化: {summary['initialized'] or '无'}")
    typer.echo(f"  已通过校验: {summary['verified'] or '无'}")
    typer.echo(f"  漂移: {summary['drifted'] or '无'}")
    typer.echo(f"  失败: {summary['failed'] or '无'}")
    for row in data["banks"]:
        if row.get("error"):
            typer.echo(f"    ! {row['bank_id']}: {row['error']}")
        if row.get("drift"):
            typer.echo(f"    ~ {row['bank_id']} drift: {row['drift']}")
    if summary["failed"]:
        raise typer.Exit(1)


@app.command()
def manifest():
    """显示 manifest 内容（经 lifecycle JSON Schema 校验）。"""
    from .memory.lifecycle import ManifestError, load_manifests

    try:
        banks = load_manifests()
    except ManifestError as exc:
        typer.echo(f"✗ Manifest 校验失败: {exc}")
        raise typer.Exit(1) from exc
    typer.echo(f"memory-bank manifest ({len(banks)} 个 Bank):")
    for b in banks:
        typer.echo(f"  - {b.bank_id} (v{b.version})")
        typer.echo(f"      purpose: {b.purpose}")
        typer.echo(f"      mission: {b.mission}")
        if b.template:
            typer.echo(f"      template: {b.template}")


if __name__ == "__main__":
    app()