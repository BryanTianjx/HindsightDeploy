"""CLI for manifest validation, Bank provisioning, drift checks and reports."""
from __future__ import annotations
import json
from pathlib import Path
from typing import Optional
import typer
from .app import settings
from .memory.api_client import HindsightClient
from .memory.lifecycle import drift, load_manifests, load_state, provision, save_state, seed_refresh

app=typer.Typer(help="Hindsight External Memory Bank lifecycle")

@app.callback()
def configure(api_url:str=typer.Option("http://127.0.0.1:8888","--api-url",envvar="HINDSIGHT_API_URL"),
              timeout:int=typer.Option(120,"--timeout")):
    """Select the Hindsight External API endpoint."""
    settings.api_url=api_url
    settings.timeout=timeout

def client()->HindsightClient:
    return HindsightClient(base_url=settings.api_url,timeout=float(settings.timeout or 120))

def emit(data:dict,path:Optional[Path]=None)->None:
    rendered=json.dumps(data,ensure_ascii=False,indent=2)
    if path:
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(rendered+"\n",encoding="utf-8")
    typer.echo(rendered)

@app.command("validate")
def validate(manifest_dir:Path=typer.Option(Path("memory-bank"),"--manifest-dir")):
    banks=load_manifests(manifest_dir)
    typer.echo(f"Schema validation passed: {len(banks)} bank(s)")
    for b in banks: typer.echo(f"  ✓ {b.bank_id} (v{b.version})")

@app.command("provision")
def provision_cmd(seed:bool=typer.Option(True,"--seed/--no-seed"),
                  manifest_dir:Path=typer.Option(Path("memory-bank"),"--manifest-dir"),
                  state_file:Path=typer.Option(Path.home()/".hindsight/state/provisioning-state.json","--state-file"),
                  report_file:Optional[Path]=typer.Option(None,"--report-file")):
    banks=load_manifests(manifest_dir)
    if not banks: raise typer.BadParameter("No manifest files found")
    report=provision(client(),banks,state_file,seed)
    data=report.to_dict(); emit(data,report_file)
    if data["summary"]["failed"]: raise typer.Exit(1)

@app.command("drift")
def drift_cmd(manifest_dir:Path=typer.Option(Path("memory-bank"),"--manifest-dir"),
              report_file:Optional[Path]=typer.Option(None,"--report-file")):
    banks=load_manifests(manifest_dir); api=client(); rows=drift(api,banks)
    data={"api_healthy":api.is_healthy(),"drifted":[x["bank_id"] for x in rows if x["drift"]],"banks":rows}
    emit(data,report_file)
    if data["drifted"]: raise typer.Exit(2)

@app.command("seed-status")
def seed_status(state_file:Path=typer.Option(Path.home()/".hindsight/state/provisioning-state.json","--state-file"),
                refresh:bool=typer.Option(True,"--refresh/--no-refresh")):
    state=load_state(state_file)
    if refresh: seed_refresh(client(),state); save_state(state,state_file)
    emit(state)

@app.command("report")
def report_cmd(manifest_dir:Path=typer.Option(Path("memory-bank"),"--manifest-dir"),
               state_file:Path=typer.Option(Path.home()/".hindsight/state/provisioning-state.json","--state-file"),
               output:Optional[Path]=typer.Option(None,"--output")):
    banks=load_manifests(manifest_dir); api=client(); rows=drift(api,banks); state=load_state(state_file)
    by_id={x["bank_id"]:x for x in rows}; results=[]
    for b in banks:
        remote=by_id[b.bank_id]; revisions=state.get("seeds",{}).get(b.bank_id,{})
        mission_drift=any(x["field"]=="mission" for x in remote["drift"])
        results.append({"bank_id":b.bank_id,"manifest_version":b.version,
          "creation":"existing" if remote["present"] else "missing",
          "initialization":"completed" if remote["present"] and not mission_drift else "pending",
          "seed_revisions":revisions,"verification":"passed" if remote["present"] else "failed",
          "drift":remote["drift"],"unmanaged_manifest_fields":remote["unmanaged_manifest_fields"]})
    data={"report_version":"1.0","api_healthy":api.is_healthy(),
      "summary":{"banks":len(results),"present":sum(x["creation"]=="existing" for x in results),
      "missing":sum(x["creation"]=="missing" for x in results),"drifted":sum(bool(x["drift"]) for x in results)},
      "banks":results}
    emit(data,output)

@app.command("baseline")
def baseline_cmd(api_url:str=typer.Option(None,"--api-url",help="Hindsight API URL"),
                 recommend:bool=typer.Option(False,"--recommend",help="输出配置建议（只读，不写文件）"),
                 env_file:Optional[Path]=typer.Option(None,"--env-file",help="只读：当前 .env，用于对照现值"),
                 output:Optional[Path]=typer.Option(None,"--output")):
    """硬件基线报告：本机与调优基线（4 vCPU / 8 GiB）的对照。

    审计 P2-8：11-30 的 CPU 调优结论来自特定 4 vCPU / 8 GiB 环境，不能
    直接当成通用最优配置。本命令报告本机硬件与该基线的差距，并在
    --recommend 时给出配置建议——**只输出建议，不写 .env**：修改线上配置
    超出本工具的授权范围。
    """
    from .ops.metrics import hardware_baseline, performance_report, recommend_configuration
    if recommend:
        emit(recommend_configuration(env_path=env_file),output); return
    report=hardware_baseline()
    api_url=api_url or settings.api_url
    measured=performance_report(api_url)
    data={"hardware":report,"measured":{k:v for k,v in measured.items() if k!="hardware"}}
    emit(data,output)

@app.command("perf")
def perf_cmd(bank_id:str=typer.Option(..., "--bank",help="bank id"),
             api_url:str=typer.Option(None,"--api-url",help="Hindsight API URL"),
             quality_file:Optional[Path]=typer.Option(None,"--quality-file",
               help="memory_quality_eval.py 的 JSON 报告，用于把召回质量与延迟一起衡量"),
             output:Optional[Path]=typer.Option(None,"--output")):
    """Recall 延迟与 token 消耗采集。

    上游确实暴露了这些数据（Prometheus 直方图 + llm-requests 端点），这里
    把它们汇总成一份报告；上游没暴露的字段明确标注为不可用，不伪造数值。

    传入 --quality-file（memory_quality_eval.py 的输出）时，会把召回质量
    与延迟一起判定——降低候选上限能换速度，但会牺牲召回精度，只看延迟会
    掩盖这个代价。
    """
    from .ops.metrics import performance_report
    api_url=api_url or settings.api_url
    api=HindsightClient(base_url=api_url,timeout=float(settings.timeout or 120))
    quality=None
    if quality_file:
        try:
            quality=json.loads(quality_file.read_text(encoding="utf-8")).get("summary")
        except (OSError, json.JSONDecodeError) as exc:
            typer.echo(f"✗ 读取质量报告失败: {exc}"); raise typer.Exit(1) from exc
    report=performance_report(api_url,quality=quality)
    report["bank"]={"bank_id":bank_id,
      "token_usage":api.token_usage(bank_id),
      "recall_llm_latency":api.recall_latency(bank_id)}
    emit(report,output)

if __name__=="__main__": app()
