"""调用 Java IAM，确认当前员工可以在哪家公司办理案件核查。"""

import httpx

from app.clients.java_http import JavaClientError, bearer_header, positive_id, post_java


class IamClient:
    """确认当前员工的案件识读资格，以及人工办理另需的售后操作权限。"""

    def __init__(self, base_url: str, service_token: str, http: httpx.AsyncClient):
        """参数: IAM 服务地址、AI 的服务凭据、调用方管理的异步 HTTP 连接。返回: 无。"""
        self.base_url = base_url.rstrip("/")
        self.url = self.base_url + "/internal/iam/access-decisions"
        self.service_token = service_token
        self.http = http

    async def current_identity(self, authorization: str, company_id: str, trace_id: str) -> dict:
        """检查这名员工在所选公司是否有案件核查权限。

        参数: authorization 是本次请求的 Bearer 登录令牌；company_id 是页面选择的公司；
            trace_id 用于在 AI 和 IAM 日志中找到同一次请求。
        返回: 包含 tenantId、companyId、actorId 的字典，三个值均为 IAM 确认的编号字符串。
        """
        return await self._check_permission(authorization, company_id, trace_id, "ai:case-brief")

    async def current_operator(self, authorization: str, company_id: str, trace_id: str) -> dict:
        """参数: 本次登录令牌、所选公司与追踪号。返回: 已获售后操作权限的当前可信身份。

        人工底稿写入额外调用此方法；调用方还须与案件识读核验取得的身份三元组逐项比较。
        """
        return await self._check_permission(
            authorization, company_id, trace_id, "aftersale:operate"
        )

    async def _check_permission(self, authorization, company_id, trace_id, permission):
        """参数: 本次登录、公司、追踪号与服务端指定权限码。返回: 精确匹配该权限回执的身份。"""
        # 1. 先检查登录请求头和所选公司编号的格式。登录是否有效、能否操作这家公司，由 IAM 判断。
        login = bearer_header(authorization)
        company = positive_id(company_id)
        # 2. 同一次访问带两份凭据：登录令牌标明哪个员工在办理，服务凭据让 IAM 识别调用它的 AI 服务。
        headers = {
            "Authorization": login,
            "X-Service-Token": self.service_token,
            "X-Trace-Id": trace_id,
        }
        # 权限由上面两个业务方法固定，页面不能自填权限码代替案件识读或售后操作权限。
        body = {"companyId": company, "permissionCode": permission}
        data = await post_java(self.http, self.url, body, headers, service="IAM")

        # 3. 页面只提供候选公司。用 IAM 回执里的租户、员工和公司限定后续查询，防止查到别人的任务。
        try:
            tenant = positive_id(data.get("tenantId"))
            actor = positive_id(data.get("userId"))
            confirmed_company = positive_id(data.get("companyId"))
        except JavaClientError as error:
            raise JavaClientError(
                "IAM_PROTOCOL_INVALID", "IAM 回执缺少有效的身份编号", 502
            ) from error
        # 4. 验证回执恰好答复本次申请。即使 IAM 请求成功，批给其他公司的权限也不能拿来办理。
        permissions = data.get("permissions")
        if (
            confirmed_company != company
            or not isinstance(permissions, list)
            or permission not in permissions
        ):
            raise JavaClientError("IAM_SCOPE_MISMATCH", "IAM 回执与申请的公司或权限不一致", 502)
        return {"tenantId": tenant, "companyId": confirmed_company, "actorId": actor}
