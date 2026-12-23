"""人工工作台的真实路由转交与浏览器脚本状态；HTTP/Node 替身仅用于测试，不进入页面。"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.review import service
from tests.material_investigation import workbench

HTML = Path(workbench.__file__).with_name("workbench.html").read_text(encoding="utf-8")
HEADERS = {"Authorization": "Bearer employee", "X-Company-Id": "4"}


@pytest.mark.parametrize("path", ["/", "/reviews"])
async def test_local_page_has_real_actions_and_no_cached_credentials(path):
    """参数: 首页或人工页。返回: 两个入口均本机禁止缓存，并使用真实业务 API。"""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=workbench.app), base_url="http://127.0.0.1:8009"
    ) as client:
        response = await client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-frame-options"] == "DENY"
    assert (
        "CONFIRM_VALUE" in response.text
        and "KEEP_UNKNOWN" in response.text
        and "WITHDRAW" in response.text
    )
    assert "/api/ai/review-workbooks/" in response.text
    assert "Java 正式补件单" in response.text and "HANDOFF_READY" in response.text
    assert not any(
        name in response.text
        for name in ("localStorage", "sessionStorage", "indexedDB", "document.cookie", "innerHTML")
    )


@pytest.mark.parametrize(
    "path", ["/reviews", "/workbench-api/login", "/api/ai/review-workbooks/" + str(uuid4())]
)
@pytest.mark.parametrize(
    "extra",
    [
        {"Origin": "https://untrusted.example"},
        {"Host": "external.local"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "null"},
    ],
)
async def test_review_page_and_apis_reject_cross_origin_or_nonlocal_host(path, extra):
    """参数: 页面或接口及跨站请求头。返回: 拒绝在路由之前发生，且错误也不能缓存。"""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=workbench.app), base_url="http://localhost:8009"
    ) as client:
        response = await client.get(path, headers=extra)
    assert response.status_code == 403 and response.json()["code"] == "ORIGIN_DENIED"
    assert response.headers["cache-control"] == "no-store"


async def test_workbench_forwards_open_get_and_four_actions_to_real_review_routes(monkeypatch):
    """参数: 服务层测试替身。返回: 页面应用使用正式路由与 schema，身份、原版本和请求号完整转交。"""
    book, run, candidate, review, draft, newer = [str(uuid4()) for _ in range(6)]
    receipt = {"workbookId": book, "workbookVersion": 8, "status": "REVIEWING", "currentRunId": run}
    opened = AsyncMock(return_value=receipt)
    viewed = AsyncMock(return_value={**receipt, "freshness": "STALE", "currentReport": None})
    changed = AsyncMock(return_value=receipt)
    monkeypatch.setattr(service, "open_workbook", opened)
    monkeypatch.setattr(service, "get_workbook", viewed)
    monkeypatch.setattr(service, "change_workbook", changed)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=workbench.app),
        base_url="http://localhost:8009",
        headers=HEADERS,
    ) as client:
        request = {"requestId": str(uuid4())}
        response = await client.post(f"/api/ai/material-runs/{run}/workbooks", json=request)
        assert response.status_code == 201 and response.headers["cache-control"] == "no-store"
        assert opened.await_args.args[2] == request
        assert (await client.get(f"/api/ai/review-workbooks/{book}")).json()["data"][
            "freshness"
        ] == "STALE"
        commands = {
            "review": {
                "candidateId": candidate,
                "decision": "CONFIRM_VALUE",
                "value": "SN10",
                "reason": "已核原图",
                "expectedPreviousReviewId": review,
            },
            "draft": {"reason": "仍不清晰", "instruction": "请关闭闪光灯再拍摄"},
            "attach": {
                "draftId": draft,
                "newRunId": newer,
                "selectionReason": "新图可以完整看到标签",
            },
            "finish": {"reason": "全部候选已逐项核对"},
        }
        for action, fields in commands.items():
            body = {"requestId": str(uuid4()), "expectedVersion": 7, **fields}
            response = await client.post(f"/api/ai/review-workbooks/{book}/{action}", json=body)
            assert response.status_code == 200
            args = changed.await_args.args
            assert args[2:4] == (action, body)
            assert args[4:6] == (HEADERS["Authorization"], HEADERS["X-Company-Id"])
        assert changed.await_count == 4
        bad = await client.post(
            f"/api/ai/review-workbooks/{book}/review", json={**body, "actorId": "another"}
        )
        assert bad.status_code == 422 and changed.await_count == 4


# 只在测试里构造最小 DOM。执行页面原脚本，检查点击后的真正请求和可见内容，不复制生产判断。
NODE_DRIVER = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const input=JSON.parse(fs.readFileSync(0,'utf8'));
const nodes=[],elements={};
class Element {
  constructor(tag){this.tagName=tag.toUpperCase();this.children=[];this._text='';this._value='';this.disabled=false;this.hidden=false;this.attributes={};this.dataset={};nodes.push(this);}
  set textContent(value){this._text=String(value);this.children=[];}
  get textContent(){return this._text+this.children.map(x=>x.textContent).join('');}
  set value(value){this._value=String(value);}
  get value(){
    if(this.tagName==='SELECT'){
      const chosen=this.children.find(x=>x.value===this._value);
      return chosen?chosen.value:(this.children[0]?.value||'');
    }
    return this._value;
  }
  get options(){return this.children;}
  append(...items){this.children.push(...items);}
  replaceChildren(...items){this.children=items;this._text='';this._value='';}
  setAttribute(name,value){this.attributes[name]=value;}
  removeAttribute(name){delete this.attributes[name];delete this[name];}
  scrollIntoView(){}
}
for(const match of input.html.matchAll(/<([a-z]+)[^>]*\bid="([^"]+)"/g)){
  elements[match[2]]=new Element(match[1]);
}
for(const value of ['CONFIRM_VALUE','KEEP_UNKNOWN','WITHDRAW']){
  const option=new Element('option');option.value=value;elements.decision.append(option);
}
const requests=[],revoked=[];let sequence=0;
const sandbox={assert,requests,revoked,console,JSON,Error,encodeURIComponent,
  document:{getElementById:id=>elements[id],createElement:tag=>new Element(tag),
    querySelectorAll:selector=>nodes.filter(x=>selector==='button'&&x.tagName==='BUTTON')},
  window:{addEventListener(){}},crypto:{randomUUID:()=>`request-${++sequence}`},
  URL:{createObjectURL:()=>`blob:${++sequence}`,revokeObjectURL:value=>revoked.push(value)},
  respond:async()=>{throw Error('未声明测试响应');},
  response:(data,status=200)=>({ok:status<400,status,json:async()=>status<400?{data}:{code:'REJECTED',message:'明确失败'},blob:async()=>({})}),
};
sandbox.fetch=async(path,options)=>{
  requests.push({path,options});return sandbox.respond(path,options);
};
vm.createContext(sandbox);
vm.runInContext(input.script,sandbox);
vm.runInContext("ui.token='fixture';ui.loginName='tenant|staff';el('company').value='4';",sandbox);
Promise.resolve(vm.runInContext('(async()=>{'+input.scenario+'})()',sandbox)).then(()=>process.stdout.write('OK')).catch(error=>{console.error(error);process.exitCode=1;});
"""


def run_page(scenario):
    """参数: 用户点击场景。返回: 无；Node 执行页面原 JavaScript，行为断言失败则显示具体栈。"""
    executable = shutil.which("node")
    if executable is None:
        pytest.skip("脚本行为测试需要 Node.js")
    script = re.search(r"<script>([\s\S]*?)</script>", HTML).group(1)
    result = subprocess.run(
        [executable, "-e", NODE_DRIVER],
        input=json.dumps({"html": HTML, "script": script, "scenario": scenario}),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "OK"


BOOK = {
    "workbookId": "book-1",
    "workbookVersion": 7,
    "status": "REVIEWING",
    "currentRunId": "run-current",
    "freshness": "CURRENT",
    "canFinish": False,
    "canAttach": False,
    "currentReport": {
        "pages": [{"pageId": "page-1", "materialId": "31", "pageNo": 1, "pageHash": "page-hash"}],
        "candidates": [
            {
                "candidateId": "candidate-1",
                "field": "serialNumber",
                "value": "MACHINE-ORIGINAL",
                "legibility": "READABLE",
                "pageId": "page-1",
                "materialId": "31",
                "pageNo": 1,
            }
        ],
    },
    "currentReviews": [
        {"reviewId": "review-withdraw", "candidateId": "candidate-1", "decision": "WITHDRAW"}
    ],
    "effectiveCandidates": [
        {"candidateId": "candidate-1", "value": "HUMAN-VALUE", "reviewed": False}
    ],
    "comparisons": [],
    "history": [{"reason": "已获准的历史理由"}],
    "runHistory": [],
    "drafts": [],
}


def test_network_retry_keeps_original_command_version_body_and_latest_withdraw_id():
    """参数: 无。返回: 改表单和查询新版本都不能改变原未确认命令，WITHDRAW 仍是前次记录。"""
    run_page(
        "const book="
        + json.dumps(BOOK)
        + r""";
renderTask({runId:'run-current',version:99,status:'SUCCEEDED',freshness:'CURRENT'});renderWorkbook(book);
el('reviewValue').value='HUMAN-CONFIRMED';el('reviewReason').value='核对了原图';
respond=async()=>{throw Error('网络中断');};await el('saveReview').onclick();
const original=JSON.parse(requests[0].options.body);
assert.equal(original.expectedVersion,7);assert.equal(original.expectedPreviousReviewId,'review-withdraw');
assert.equal(original.value,'HUMAN-CONFIRMED');assert(ui.pendingReview);
renderWorkbook({...book,workbookVersion:9});el('reviewValue').value='SHOULD-NOT-REPLACE';
respond=async(path,options)=>response(options.method==='POST'?{workbookId:'book-1',workbookVersion:8,status:'REVIEWING',currentRunId:'run-current'}:{...book,workbookVersion:9});
await el('retryWorkbook').onclick();
assert.deepEqual(JSON.parse(requests[1].options.body),original);
assert.equal(ui.pendingReview,null);assert.equal(ui.workbook.workbookVersion,9);
assert.equal(requests[1].path,'/api/ai/review-workbooks/book-1/review');
assert.equal(requests[1].options.cache,'no-store');
"""
    )


def test_keep_unknown_submits_null_and_machine_value_is_never_replaced_in_table():
    """参数: 无。返回: 保留未知不能夹带值；机器原值与人工解释分别展示。"""
    run_page(
        "const book="
        + json.dumps(BOOK)
        + r""";
book.currentReviews=[];book.effectiveCandidates[0].reviewed=true;book.effectiveCandidates[0].decision='CONFIRM_VALUE';
renderWorkbook(book);assert(el('candidates').textContent.includes('MACHINE-ORIGINAL'));assert(el('candidates').textContent.includes('HUMAN-VALUE'));
el('reviewValue').value='do-not-send';el('decision').value='KEEP_UNKNOWN';el('decision').onchange();el('reviewReason').value='仍然反光';
respond=async()=>{throw Error('待确认');};await el('saveReview').onclick();
const body=JSON.parse(requests[0].options.body);
assert.equal(body.value,null);assert.equal(body.expectedPreviousReviewId,null);
assert.equal(el('reviewValue').value,'');assert.equal(body.decision,'KEEP_UNKNOWN');
"""
    )


def test_stale_hides_all_old_body_and_keeps_open_draft_attach_metadata():
    """参数: 无。返回: STALE 不显示旧机器值、人工理由或草稿正文，但仍可关联成功新轮。"""
    run_page(
        "const book="
        + json.dumps(BOOK)
        + r""";
renderWorkbook(book);el('reviewReason').value='OLD-INPUT';ui.previewUrl='blob:old';
renderWorkbook({...book,status:'WAITING_MATERIAL',freshness:'STALE',canAttach:true,
  drafts:[{draftId:'draft-1',sourceRunId:'run-current',status:'OPEN',visible:false,reason:'OLD-DRAFT-SECRET',instruction:'OLD-INSTRUCTION'}]});
assert.equal(el('candidates').textContent,'');assert.equal(el('candidateDetail').textContent,'');assert.equal(el('reviewHistory').textContent,'');
assert.equal(el('reviewReason').value,'');assert(!el('drafts').textContent.includes('OLD-DRAFT-SECRET'));
assert(revoked.includes('blob:old'));assert.equal(el('attachRun').disabled,false);assert.equal(el('saveReview').disabled,true);
el('newRunId').value='new-successful-run';el('selectionReason').value='新照片完整清楚';
respond=async()=>{throw Error('待确认');};await el('attachRun').onclick();
const body=JSON.parse(requests[0].options.body);
assert.equal(body.expectedVersion,7);assert.equal(body.draftId,'draft-1');
assert.equal(body.newRunId,'new-successful-run');assert.equal(requests[0].path,'/api/ai/review-workbooks/book-1/attach');
"""
    )


def test_original_image_uses_workbook_current_round_and_authenticated_blob_fetch():
    """参数: 无。返回: 人工页原图来自底稿当前轮，不误用上方正在查看的其他材料任务。"""
    run_page(
        "const book="
        + json.dumps(BOOK)
        + r""";
renderWorkbook(book);el('runId').value='other-run';respond=async()=>response({});
await el('candidatePage').onclick();
assert.equal(requests[0].path,'/api/ai/material-runs/run-current/pages/page-1');
assert.equal(requests[0].options.headers.Authorization,'Bearer fixture');
assert.equal(el('preview').hidden,false);
el('company').value='5';el('company').onchange();assert.equal(el('preview').hidden,true);assert.equal(el('candidateDetail').textContent,'');
assert.equal(revoked.length,1);
"""
    )


@pytest.mark.parametrize(
    "action,fields",
    [
        ("draft", {"draftReason": "原图反光", "draftInstruction": "请从侧面补拍"}),
        ("finish", {"finishReason": "已逐个核对"}),
    ],
)
def test_draft_and_finish_submit_independent_workbook_version(action, fields):
    """参数: 草稿或完成动作。返回: 两动作只提交人工命令，不启动模型或修改原材料任务。"""
    setup = (
        "const book="
        + json.dumps({**BOOK, "canFinish": action == "finish"})
        + ";renderWorkbook(book);"
    )
    setup += "".join(
        f"el({json.dumps(key)}).value={json.dumps(value)};" for key, value in fields.items()
    )
    button = "createDraft" if action == "draft" else "finishWorkbook"
    run_page(
        setup
        + f"respond=async()=>{{throw Error('待确认');}};await el('{button}').onclick();"
        + f"assert.equal(requests[0].path,'/api/ai/review-workbooks/book-1/{action}');"
        + "assert.equal(JSON.parse(requests[0].options.body).expectedVersion,7);"
        + "assert.equal(requests.length,1);"
    )


def test_finished_workbook_disables_further_mutations():
    """参数: 无。返回: HANDOFF_READY 只可查看，不能继续判断、补件或关联新轮。"""
    run_page(
        "renderWorkbook("
        + json.dumps({**BOOK, "status": "HANDOFF_READY"})
        + ");"
        + "for(const id of ['saveReview','createDraft','attachRun','finishWorkbook'])"
        + "assert.equal(el(id).disabled,true);"
    )


def test_explicit_version_rejection_requires_refresh_before_ending_pending_command():
    """参数: 无。返回: 并发冲突后保持原命令，刷新和明确结束之后才允许另一笔人工操作。"""
    run_page(
        "const book="
        + json.dumps(BOOK)
        + r""";
renderWorkbook(book);el('reviewValue').value='SN10';el('reviewReason').value='按原图核对';
respond=async()=>response(null,409);await el('saveReview').onclick();
const original=ui.pendingReview.body.requestId;
assert(ui.pendingReview.rejected);assert.equal(el('endRejected').disabled,true);
respond=async()=>response({...book,workbookVersion:8});await el('loadWorkbook').onclick();
assert.equal(ui.pendingReview.body.requestId,original);assert.equal(el('endRejected').disabled,false);
el('endRejected').onclick();assert.equal(ui.pendingReview,null);assert.equal(ui.workbook.workbookVersion,8);
"""
    )
