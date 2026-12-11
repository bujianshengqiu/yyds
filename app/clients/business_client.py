"""通过固定的 Java Business 接口申请单案件授权、读取事实和核对查看范围。"""

from uuid import UUID, uuid5

import httpx

from app.clients.java_http import JavaClientError, bearer_header, positive_id, post_java


def _uuid(value: UUID | str) -> str:
    """参数: 任务、授权或操作编号。返回: 适合写入 Java 请求体的标准 UUID 字符串。"""
    if isinstance(value, UUID):
        return str(value)
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise JavaClientError("INVALID_UUID", "任务、授权或操作需要有效的 UUID", 400) from error


class BusinessClient:
    """每个公共方法对应一个 Java 接口。由调用方决定在核查流程的哪一步使用它。"""

    def __init__(self, base_url: str, service_token: str, http: httpx.AsyncClient):
        """参数: Business 服务地址、AI 的服务凭据、调用方管理的异步 HTTP 连接。返回: 无。"""
        self.base_url = base_url.rstrip("/")
        self.service_token = service_token
        self.http = http

    def _headers(self, trace_id: str) -> dict[str, str]:
        """参数: 追踪号。返回: Business 识别 AI 服务和追踪此次调用所需的两个请求头。"""
        return {"X-Service-Token": self.service_token, "X-Trace-Id": trace_id}

    def _employee_headers(
        self, trace_id: str, authorization: str, company_id: str
    ) -> dict[str, str]:
        """参数: 追踪号、员工的 Bearer 登录令牌、当前公司。返回: 包含员工身份的请求头。"""
        # 员工发起签发、查看或重新核查时，Java 会按他当前选择的公司校验登录身份和案件访问权。
        headers = self._headers(trace_id)
        headers["Authorization"] = bearer_header(authorization)
        headers["X-Company-Id"] = positive_id(company_id)
        return headers

    async def create_grant(
        self,
        run_id: UUID,
        case_id: str,
        company_id: str,
        authorization: str,
        trace_id: str,
        *,
        command_id: UUID | None = None,
        generation: int = 0,
        profile: str = "CASE_BRIEF_V1",
    ) -> dict:
        """请 Java 为这名员工的这笔任务签发一份单案件只读授权。

        参数: run_id 为 AI 任务编号；case_id 为原案件；company_id 为当前公司；
            authorization 为员工登录令牌；trace_id 为追踪号；续权还传稳定命令号及 Java 当前代次。
            profile 为本地任务冻结的工具范围，知识问答需要独立授权。
        返回: Java 的授权回执，包含 grantId、runId、案件归属、状态、代次和 expiresAt。
        """
        run = _uuid(run_id)
        case = positive_id(case_id)
        # 1. 以当前员工身份向具体案件申请授权，让随后在后台运行的 Worker 只能查这笔案件。
        url = f"{self.base_url}/api/business/aftersale-cases/{case}/agent-authorizations"
        headers = self._employee_headers(trace_id, authorization, company_id)
        # 2. 首次授权从 runId 生成固定命令号，续权沿用本次按钮操作的命令号。重试才查得到同一份回执。
        #    把已知授权代次一起传给 Java，避免针对已改变的授权再签发。
        body = {
            "runId": run,
            "commandId": _uuid(command_id) if command_id else str(uuid5(UUID(run), "grant-create")),
            "toolProfile": profile,
            "expectedGrantGeneration": generation,
        }
        receipt = await post_java(self.http, url, body, headers, service="BUSINESS")
        # 3. 核对回执里的任务、工具范围、案件和公司。拿错任何一项，后续取证就可能超出本人授权。
        self._check_grant_receipt(receipt, run)
        if receipt.get("toolProfile") != profile:
            raise JavaClientError("GRANT_SCOPE_MISMATCH", "签发的工具许可与本次申请不一致", 502)
        if (
            str(receipt.get("caseId")) != case
            or str(receipt.get("companyId")) != headers["X-Company-Id"]
        ):
            raise JavaClientError("GRANT_SCOPE_MISMATCH", "授权回执的案件或公司不匹配", 502)
        return receipt

    async def lookup_grant(
        self, run_id: UUID, trace_id: str, command_id: UUID | None = None
    ) -> dict:
        """按原授权命令查回执，供申请超时后确认 Java 是否已受理。

        参数: run_id 是原任务编号，trace_id 是追踪号，续权时还需要原 command_id。
        返回: 原命令对应的授权回执。Java 返回未找到时，向调用方传递该错误。
        """
        run = _uuid(run_id)
        url = self.base_url + "/internal/business/agent-authorizations/lookup"
        # 创建和查询使用同一个确定的命令号，重复查询不会申请第二份授权。
        body = {
            "runId": run,
            "commandId": _uuid(command_id) if command_id else str(uuid5(UUID(run), "grant-create")),
        }
        receipt = await post_java(self.http, url, body, self._headers(trace_id), service="BUSINESS")
        self._check_grant_receipt(receipt, run)
        return receipt

    # @staticmethod 表示这段校验只用传进来的回执和任务编号，调用时 Python 不会自动传入 self。
    @staticmethod
    def _check_grant_receipt(receipt: dict, run: str) -> None:
        """参数: Java 回执、原任务编号。返回: 无；回执必须标识该任务和一份案件核查授权。"""
        if receipt.get("runId") != run or receipt.get("toolProfile") not in (
            "CASE_BRIEF_V1",
            "CASE_KNOWLEDGE_V1",
        ):
            raise JavaClientError("GRANT_SCOPE_MISMATCH", "授权回执与任务或工具范围不匹配", 502)
        try:
            _uuid(receipt.get("grantId"))
        except JavaClientError as error:
            raise JavaClientError(
                "BUSINESS_PROTOCOL_INVALID", "授权回执缺少有效的 grantId", 502
            ) from error

    async def tool(
        self,
        code: str,
        run_id: UUID,
        grant_id: UUID,
        operation_id: UUID,
        expected_basis_hash: str | None,
        trace_id: str,
    ) -> dict:
        """读取与本次授权关联的案件背景、待办阻碍或交付链。

        参数: code 为固定工具码；run_id、grant_id 为任务与授权编号；operation_id 标识一次工具操作；
            expected_basis_hash 为已知依据摘要（首次读取背景时可为 None）；trace_id 为追踪号。
        返回: Java 事实回执，含 facts、basisHash、complete 和 projectionVersion。
        """
        # 1. Worker 只允许调用下面三项案件只读工具。即使模型建议其他名称，也不能拼成一个 Java 接口。
        if code not in ("case-context", "case-blockers", "delivery-chain"):
            raise JavaClientError("TOOL_NOT_ALLOWED", "案件核查没有开放此工具", 403)
        # 2. 带任务授权和操作号取证。首次没有摘要，后续带上次摘要，请 Java 检查案件是否变化。
        url = f"{self.base_url}/internal/business/agent-tools/{code}"
        body = {
            "runId": _uuid(run_id),
            "grantId": _uuid(grant_id),
            "operationId": _uuid(operation_id),
            "expectedBasisHash": expected_basis_hash,
            "arguments": {},
        }
        data = await post_java(self.http, url, body, self._headers(trace_id), service="BUSINESS")
        # 3. 先确认 Java 按约定返回事实列表。原字段、来源版本以及引用能否对上，由调查图逐条检查。
        if data.get("projectionVersion") != "CASE_BRIEF_V1" or not isinstance(
            data.get("facts"), list
        ):
            raise JavaClientError(
                "BUSINESS_PROTOCOL_INVALID", "工具回执缺少约定的事实列表或版本", 502
            )
        return data

    async def validate_basis(
        self, run_id: UUID, grant_id: UUID, expected_basis_hash: str, trace_id: str
    ) -> dict:
        """请 Java 核对当前案件事实是否仍与读取时一致。

        参数: run_id 为原任务；grant_id 为原授权；expected_basis_hash 为先前记录的依据摘要；
            trace_id 为本次追踪号。
        返回: Java 的依据核对回执，含 basisHash 和 validatedAt，业务变更时传递 Java 的错误。
        """
        url = self.base_url + "/internal/business/agent-runs/validate-basis"
        body = {
            "runId": _uuid(run_id),
            "grantId": _uuid(grant_id),
            "expectedBasisHash": expected_basis_hash,
        }
        data = await post_java(self.http, url, body, self._headers(trace_id), service="BUSINESS")
        # 调查可能跨越几次模型调用。只有 Java 回应了同一份依据并给出核对时间，才能继续使用先前证据。
        if data.get("basisHash") != expected_basis_hash or not data.get("validatedAt"):
            raise JavaClientError("BUSINESS_PROTOCOL_INVALID", "依据核对回执与原依据不一致", 502)
        return data

    async def view(
        self,
        run_id: UUID,
        case_id: str,
        company_id: str,
        authorization: str,
        expected_basis_hash: str | None,
        trace_id: str,
    ) -> dict:
        """按员工当前身份查询报告或证据的可见范围。

        参数: run_id、case_id 为原任务与案件；company_id、authorization 为查看人的公司和登录令牌；
            expected_basis_hash 为原依据摘要（尚未取证时可以为空）；trace_id 为追踪号。
        返回: Java 查看回执，含 freshness 和允许展示的 allowedFields，交给后续业务按字段使用。
        """
        run = _uuid(run_id)
        case = positive_id(case_id)
        url = f"{self.base_url}/api/business/aftersale-cases/{case}/agent-view-decisions"
        headers = self._employee_headers(trace_id, authorization, company_id)
        body = {"runId": run, "expectedBasisHash": expected_basis_hash}
        data = await post_java(self.http, url, body, headers, service="BUSINESS")
        # 查看范围针对“这位员工现在查看这笔任务”。错任务、错案件、错公司都不能据此展示报告。
        if data.get("runId") != run or str(data.get("caseId")) != case:
            raise JavaClientError("VIEW_SCOPE_MISMATCH", "查看回执的任务或案件不匹配", 502)
        if str(data.get("companyId")) != headers["X-Company-Id"] or not isinstance(
            data.get("allowedFields"), list
        ):
            raise JavaClientError("VIEW_SCOPE_MISMATCH", "查看回执缺少本公司的字段许可", 502)
        return data

    async def authorization_state(self, run, authorization, trace_id):
        """参数: 原任务、本人当前登录令牌、追踪号。返回: Java 确认的最新授权代次。"""
        case_id = positive_id(run["case_id"])
        url = f"{self.base_url}/api/business/aftersale-cases/{case_id}/agent-authorization-state"
        headers = self._employee_headers(trace_id, authorization, run["company_id"])
        data = await post_java(
            self.http, url, {"runId": _uuid(run["run_id"])}, headers, service="BUSINESS"
        )
        # 续权要从 Java 已签发的代次出发。只接受与同一任务、案件和工具范围相符的正整数代次；
        # 公司来自本次员工请求头。回执缺字段或代次异常时，交给续权流程处理，不能猜下一代是多少。
        generation = data.get("latestGeneration")
        if (
            data.get("runId") != str(run["run_id"])
            or str(data.get("caseId")) != run["case_id"]
            or data.get("toolProfile") != run["profile"]
            or type(generation) is not int
            or generation < 1
        ):
            raise JavaClientError("GRANT_SCOPE_MISMATCH", "授权历史与本任务不一致", 502)
        return generation

    async def revoke(self, run_id, grant_id, trace_id):
        """参数: 原任务、已核对归属的授权编号、追踪号。返回: 无，Java 已确认撤权。"""
        # 本地取消先阻止报告发布；这里用授权号和任务号撤回 Java 的取证许可，两步分别确认。
        url = f"{self.base_url}/api/business/agent-authorizations/{_uuid(grant_id)}/revocations"
        await post_java(
            self.http,
            url,
            {"runId": _uuid(run_id)},
            self._headers(trace_id),
            service="BUSINESS",
            allow_empty=True,
        )

    async def check_case_access(self, run, authorization, trace_id):
        """参数: 任务行、本人登录令牌、追踪号。返回: 无，Java 已确认能访问原售后案件。"""
        url = f"{self.base_url}/api/business/aftersale-cases/{positive_id(run['case_id'])}"
        headers = self._employee_headers(trace_id, authorization, run["company_id"])
        # 查询能否成功就是这一步需要的结论；后续操作仍使用本人任务，案件详情正文不用复制进 AI 库。
        case = await post_java(self.http, url, {}, headers, service="BUSINESS", method="GET")
        if run["profile"] == "CASE_KNOWLEDGE_V1" and str(case.get("caseId")) != run["case_id"]:
            raise JavaClientError("CASE_SCOPE_MISMATCH", "Java 未确认本次调查所属案件", 502)
