"""调查报告的业务校验。沿着“必查完成→状态一致→资金核实→引用支撑”阅读即可。

调用位置：services/case_investigation.py的investigate第5步调用validate_report。
输入state由graphs/case_investigation.py的四节点调查图创建并填充：
- candidate：collect_report用CandidateReport.model_validate_json解析出的项目报告模型对象。
  因此candidate.caseType是对象属性，candidate.confirmedFacts中的每项也是项目定义的模型对象。
- evidence：tools/case_investigation.py的query_case_facts登记的Java字段来源列表。
- toolResults：实际完成的工具结果字典，键是工具名称，不能由模型自己声明“已经查过”。
- allowedActions：Java回执确认的当前允许动作列表，用于核对模型的下一步建议。

本文件再创建facts和evidence两个普通字典：前者按字段名查原值，后者按E编号查来源。
示例形状：facts["refund.status"] = "PENDING"；evidence["E8"] = 一份字段来源字典。
refund.status在这里是字典中的完整字符串键，不是访问Python对象的status属性或直接执行SQL。
所有check_*函数都是本文件的普通业务函数，没有装饰器或框架自动校验；由validate_report显式调用。
"""

from app.errors import AppError

# AppError是本项目errors.py定义的异常，接收错误码、说明和HTTP状态。
# raise AppError会停止当前校验，由investigation_main.py的异常处理器转换成页面错误响应。
# 以下大写名称是项目定义的常量，Python/框架不会自动生成这些业务规则。
# 每行说明一个真实业务阶段：页面名称、唯一建议动作、动作说明、应当处理的岗位。
# 岗位由业务规则确定，不能让模型把“检查原退款结果”改成“再付一次钱”。
# STAGES是字典，值是四项元组。例如STAGES["REFUND_PENDING"][1]取该阶段的动作码。
STAGES = {
    "NOT_CREATED": (
        "资料已提交，尚未安排办理",
        "REVIEW_HANDLING",
        "审核资料并安排办理",
        "审核主管",
    ),
    "WAITING_CUSTOMER": (
        "等待药店确认处理安排",
        "WAIT_CUSTOMER_CONFIRMATION",
        "跟进药店确认",
        "销售客服",
    ),
    "WAITING_REPAIR_RECEIPT": (
        "等待平台仓库收货",
        "RECEIVE_REPAIR_DEVICE",
        "核对并接收异常药品",
        "仓库人员",
    ),
    "REPAIRING": ("药品复核处理中", "REPAIR_AND_TEST", "完成GSP复核并记录结果", "质量人员"),
    "WAITING_DELIVERY": (
        "复核通过，等待交付",
        "DELIVER_DEVICE",
        "登记处理后药品的实际交付",
        "仓库人员",
    ),
    "WAITING_DELIVERY_CONFIRMATION": (
        "药品已交付，等待药店领取确认",
        "WAIT_CUSTOMER_COLLECTION",
        "跟进药店领取确认",
        "销售客服",
    ),
    "DELIVERED": ("药店已领取，等待结案", "CLOSE_CASE", "核对完成事实并结案", "销售客服"),
    "WAITING_RETURN": (
        "等待退回药品验收",
        "RECEIVE_RETURN_DEVICE",
        "核对退回药品并完成验收",
        "仓库人员",
    ),
    "RETURN_EXCEPTION": (
        "退回验收异常，等待处理",
        "REVIEW_RETURN_EXCEPTION",
        "复核验收异常并协调处理",
        "审核主管",
    ),
    "WAITING_REFUND_APPROVAL": (
        "退回验收通过，等待退款审核",
        "REVIEW_REFUND",
        "核对原付款并审核退款",
        "财务人员",
    ),
    "REFUND_PENDING": (
        "退款处理中",
        "CHECK_ORIGINAL_REFUND_RESULT",
        "查询原退款请求的渠道结果",
        "财务人员",
    ),
    "REFUNDED": ("退款成功，等待结案", "CLOSE_CASE", "核对渠道退款成功事实并结案", "销售客服"),
    "CLOSED": ("已结案", "NO_FURTHER_ACTION", "查看已保存的办理结果", "无待办岗位"),
}
# 没有“键:值”的这两组大括号是Python集合set；“stage in 集合”用来判断阶段是否属于这类流程。
REPAIR_STAGES = {
    "NOT_CREATED",
    "WAITING_CUSTOMER",
    "WAITING_REPAIR_RECEIPT",
    "REPAIRING",
    "WAITING_DELIVERY",
    "WAITING_DELIVERY_CONFIRMATION",
    "DELIVERED",
    "CLOSED",
}
REFUND_STAGES = {
    "NOT_CREATED",
    "WAITING_CUSTOMER",
    "WAITING_RETURN",
    "RETURN_EXCEPTION",
    "WAITING_REFUND_APPROVAL",
    "REFUND_PENDING",
    "REFUNDED",
    "CLOSED",
}


def validate_report(state: dict) -> dict:
    """按业务顺序检查候选报告，所有步骤通过后才组织可以展示的内容。

    参数: state是execute_investigation返回的普通字典，含候选模型对象、工具记录和Java事实。
    返回: 可展示的报告字典；任何关键条件不成立就抛出AppError，不发布自由文本。
    """
    # 从state字典取出已经解析的CandidateReport对象。后续用属性访问字段，不再解析JSON。
    candidate = state["candidate"]
    if candidate is None:
        raise AppError("REPORT_INVALID", "调查尚未形成候选报告", 502)

    # 1、把本轮证据整理成两张普通字典：按字段查原值，按E编号查来源。
    # handlingRecord.*是多条操作历史，不把它们覆盖成一个所谓的“当前值”。
    facts = {}
    evidence = {}
    for item in state["evidence"]:
        # 字典赋值把每份来源登记到其E编号下，例如evidence["E8"] = item。
        # item的evidenceId/fieldPath/value由query_case_facts检查并登记，不接受模型自造来源。
        evidence[item["evidenceId"]] = item
        # startswith是Python字符串方法，返回是否以给定文本开头的布尔值。
        # 操作历史允许出现多条同名字段，排除它们后facts只用于查询“当前业务事实”。
        if not item["fieldPath"].startswith("handlingRecord."):
            facts[item["fieldPath"]] = item["value"]

    # 2、先确认必要查询真的完成。没有执行退款查询，不等于查过且没有退款记录。
    case_type = check_required_queries(candidate, facts, state["toolResults"])

    # 3、核对办理阶段和实际操作。测试通过、交付、客户领取是三个不同事实。
    stage = check_handling_facts(candidate, facts, case_type)

    # 4、单独检查资金。原机验收接受不能代替退款成功事实，金额也不能从问题中猜。
    check_refund_facts(candidate, facts, case_type, stage)

    # 5、先确认引用属于本轮且用途正确，再确认原值确实支持这项结论。
    # 两项检查必须同时通过；“引用存在”和“这句话是真的”不是同一件事。
    check_claim_references(candidate, evidence, facts, case_type, stage)
    check_claim_values(candidate, facts)

    # 6、建议动作同时服从当前阶段和Java允许范围。模型不能建议跳过审核或重复付款。
    # stage已经通过前面的阶段校验；[1]是STAGES元组第二项，保存本阶段唯一建议动作码。
    expected_action = STAGES[stage][1]
    if (
        candidate.suggestedActionCode != expected_action
        or expected_action not in state["allowedActions"]
    ):
        raise AppError("REPORT_ACTION_INVALID", "报告建议不属于当前案件允许的下一步", 422)

    # 7、只使用已核验字段组织中文。候选报告中的任意自由文字不会直接进入“已确认事实”。
    return format_verified_report(candidate, facts, case_type, stage)


def check_required_queries(candidate, facts: dict, tool_results: dict) -> str:
    """检查最低取证要求，同时确认模型没有擅自改变案件类型。

    参数: candidate为图中解析的CandidateReport对象；facts由validate_report按字段整理；
        tool_results由实际工具执行写入，形如{"read_handling_progress": 工具回执}。
    返回: Java确认的案件类型REPAIR或RETURN_REFUND。
    """
    # 只读概况只能知道“有这一件案件”，不能知道它已经修到或退到哪一步。
    # “键 in 字典”检查键是否存在；这里确认程序真的登记了办理查询结果，不检查模型说了什么。
    if "read_handling_progress" not in tool_results:
        raise AppError("REQUIRED_TOOL_MISSING", "尚未查询实际办理进度，不能发布调查报告", 422)
    # get是Python字典方法，缺少键时返回None；未知类型会被下面的业务判断拒绝。
    case_type = facts.get("case.requestType")
    if case_type not in ("REPAIR", "RETURN_REFUND") or candidate.caseType != case_type:
        raise AppError("REPORT_CASE_TYPE_INVALID", "报告中的案件类型与实际案件不一致", 422)
    # 退款案件必须核对实物和资金，不能只查验收后就宣布退款已完成。
    if case_type == "RETURN_REFUND" and "read_refund_progress" not in tool_results:
        raise AppError("REQUIRED_TOOL_MISSING", "退货退款案件尚未核对资金结果", 422)
    return case_type


def check_handling_facts(candidate, facts: dict, case_type: str) -> str:
    """核对实际办理阶段，以及支撑这个阶段的复核、验收和交付记录。

    参数: candidate为候选报告；facts为Java字段原值；case_type为已确认案件类型。
    返回: 已核实的办理阶段；阶段与原操作不一致时停止发布。
    """
    stage = facts.get("handling.stage")
    allowed_stages = REPAIR_STAGES
    if case_type == "RETURN_REFUND":
        allowed_stages = REFUND_STAGES
    # 登记状态READY_FOR_REVIEW不能代替实际办理阶段，模型也不能自行推进阶段。
    if stage not in allowed_stages or candidate.progressCode != stage:
        raise AppError("REPORT_STAGE_INVALID", "报告阶段与当前案件的实际办理阶段不符", 422)
    lookup = facts.get("handling.lookupResult")
    if stage == "NOT_CREATED" and lookup != "NOT_CREATED":
        raise AppError("HANDLING_FACTS_INVALID", "尚未安排阶段与办理查询结果矛盾", 502)
    if stage != "NOT_CREATED" and lookup != "FOUND":
        raise AppError("HANDLING_FACTS_INVALID", "当前阶段缺少已找到的办理记录", 502)
    if lookup == "FOUND" and facts.get("handling.requestType") != case_type:
        raise AppError("HANDLING_FACTS_INVALID", "办理记录与案件申请类型不一致", 502)

    # 列出本阶段必须已经发生的操作。这里只检查明确true，缺字段不能当作已完成。
    # required_true_fields是本方法新建的列表；append按当前阶段加入待核对字段名。
    required_true_fields = []
    if case_type == "REPAIR":
        if stage in ("WAITING_DELIVERY", "WAITING_DELIVERY_CONFIRMATION", "DELIVERED", "CLOSED"):
            required_true_fields.append("handling.testPassed")
        if stage in ("WAITING_DELIVERY_CONFIRMATION", "DELIVERED", "CLOSED"):
            required_true_fields.append("handling.deliveryRecorded")
        if stage in ("DELIVERED", "CLOSED"):
            required_true_fields.append("handling.customerCollected")
    elif stage in ("WAITING_REFUND_APPROVAL", "REFUND_PENDING", "REFUNDED", "CLOSED"):
        required_true_fields.append("handling.returnAccepted")
    for field in required_true_fields:
        # “is not True”要求原值确实是布尔True。None、数字1和字符串"true"都不能冒充完成事实。
        if facts.get(field) is not True:
            raise AppError("HANDLING_FACTS_INVALID", f"当前阶段缺少已完成事实：{field}", 502)
    return stage


def check_refund_facts(candidate, facts: dict, case_type: str, stage: str) -> None:
    """把本笔退款记录、办理金额和模型金额放在一起核对。

    参数: candidate为CandidateReport对象；facts由validate_report整理；
        case_type、stage为前两个校验函数已经核实的案件类型和办理阶段。
    返回: 无；金额、币种、成功凭据或办理关联矛盾时抛出异常。
    """
    amount = facts.get("refund.amount_fen")
    currency = facts.get("refund.currency")
    status = facts.get("refund.status")
    lookup = facts.get("refund.lookupResult")
    if case_type == "RETURN_REFUND":
        if lookup == "FOUND":
            # type是Python内置函数，返回对象的实际类型；这里必须恰好是int。
            # 不能改成isinstance(amount, int)，因为Python的bool是int子类，True也会通过。
            # 金额使用整数分，拒绝True、字符串和小数；不能把189900分误当189900元。
            if type(amount) is not int or amount <= 0 or currency != "CNY":
                raise AppError("REFUND_FACTS_INVALID", "退款金额或币种不符合业务约定", 502)
            if amount != facts.get("handling.refund_amount_fen") or currency != facts.get(
                "handling.currency"
            ):
                raise AppError("REFUND_FACTS_INVALID", "本笔退款与当前办理金额或币种不一致", 502)
            if status not in ("PENDING", "SUCCEEDED") or not facts.get("refund.refundNo"):
                raise AppError("REFUND_FACTS_INVALID", "已找到退款但缺少合法状态或退款编号", 502)
            # 比较状态得到预期布尔值，再与Java的成功标记作严格布尔核对。
            # 例如status=PENDING时，成功标记必须明确为False，缺少该字段不能当成False。
            expected_success = status == "SUCCEEDED"
            actual_success = facts.get("refund.confirmed_success")
            if actual_success is not expected_success:
                raise AppError("REFUND_FACTS_INVALID", "退款状态与可信成功标记矛盾", 502)
        elif lookup == "NOT_CREATED":
            # 明确查无退款时，不能同时返回金额或退款编号，制造“其实已经有退款”的假象。
            if status != "NOT_CREATED" or amount is not None or currency is not None:
                raise AppError("REFUND_FACTS_INVALID", "未创建退款与状态或金额矛盾", 502)
            if (
                facts.get("refund.refundNo") is not None
                or facts.get("refund.confirmed_success") is not False
            ):
                raise AppError("REFUND_FACTS_INVALID", "未创建退款与编号或成功标记矛盾", 502)
        else:
            raise AppError("REFUND_FACTS_INVALID", "退货退款案件缺少明确的退款查询结果", 502)

        # 同一件售后的办理阶段与资金结果必须对得上，不能把相互矛盾的事实拼成答案。
        expected_status = "NOT_CREATED"
        if stage == "REFUND_PENDING":
            expected_status = "PENDING"
        elif stage in ("REFUNDED", "CLOSED"):
            expected_status = "SUCCEEDED"
        if status != expected_status:
            raise AppError("REFUND_FACTS_INVALID", "办理阶段与资金结果矛盾，需要业务人员核对", 409)

    # 无退款时两个候选字段也必须为None；理赔问题不能凭空带出一笔金额。
    if candidate.refundAmountFen != amount or candidate.currency != currency:
        raise AppError("REPORT_AMOUNT_INVALID", "模型报告中的退款金额或币种与原记录不一致", 422)


def check_claim_references(
    candidate, evidence: dict, facts: dict, case_type: str, stage: str
) -> None:
    """检查每项结论使用的E编号及来源用途，避免拿验收记录证明退款成功。

    参数: candidate为CandidateReport对象；evidence由validate_report按E编号建立；
        facts是同一函数按字段建立的原值字典；case_type和stage已经核实。
    返回: 无；引用不存在、字段不全、用途不符或遗漏必要结论时抛出异常。
    """
    # 每种结论明确列出必须引用的字段。HANDLING_STAGE的用途还要与当前阶段一致。
    # rules是本方法定义的普通嵌套字典，不是框架规则引擎。
    # 外层键是结论类型；内层“字段名:用途码”说明该结论必须引用哪些事实、来源允许怎样使用。
    # 如RETURN_ACCEPTED只能用handling.returnAccepted并具有RETURN_ACCEPTED用途的来源证明。
    rules = {
        "CASE_TYPE": {"case.requestType": "CASE_CONTEXT"},
        "HANDLING_STAGE": {"handling.stage": stage},
        "REPAIR_TEST_PASSED": {"handling.testPassed": "REPAIR_TEST_PASSED"},
        "RETURN_ACCEPTED": {"handling.returnAccepted": "RETURN_ACCEPTED"},
        "DEVICE_COLLECTED": {"handling.customerCollected": "CUSTOMER_COLLECTED"},
        "DEVICE_NOT_COLLECTED": {"handling.customerCollected": "CUSTOMER_COLLECTED"},
        "NO_REFUND": {"refund.lookupResult": "REFUND_LOOKUP", "refund.status": "REFUND_LOOKUP"},
    }
    for claim_type in ("REFUND_PENDING", "REFUND_SUCCEEDED"):
        rules[claim_type] = {
            "refund.lookupResult": "REFUND_LOOKUP",
            "refund.status": claim_type,
            "refund.amount_fen": "REFUND_AMOUNT",
            "refund.currency": "REFUND_AMOUNT",
            "refund.confirmed_success": claim_type,
        }
    # “成功”必须追溯到本笔渠道流水和成功时间，不能只引用一条聚合状态标签。
    # update是Python字典方法，将下面的字段要求追加到已经建立的退款成功规则中。
    rules["REFUND_SUCCEEDED"].update(
        {
            "refund.refundNo": "REFUND_NUMBER",
            "refundFact.externalRefundNo": "REFUND_SUCCEEDED",
            "refundFact.succeededAt": "REFUND_SUCCEEDED",
        }
    )
    # set是Python内置集合类型，输入E编号列表后自动去重；长度减少就表示模型重复填写引用。
    # set(evidence)取得来源字典的全部键，也就是本轮真实存在的E编号。
    # issubset是集合方法，返回“当前集合中的每一项是否都在目标集合中”。
    report_ids = set(candidate.evidenceIds)
    available_evidence_ids = set(evidence)
    if len(report_ids) != len(candidate.evidenceIds) or not report_ids.issubset(
        available_evidence_ids
    ):
        raise AppError("REPORT_REFERENCE_INVALID", "报告包含重复或不属于本轮的引用", 422)

    # seen_types由本方法创建，add逐项登记已经检查的结论类型，防止重复或遗漏结论。
    seen_types = set()
    repair_only = {"REPAIR_TEST_PASSED", "DEVICE_COLLECTED", "DEVICE_NOT_COLLECTED"}
    refund_only = {"RETURN_ACCEPTED", "REFUND_PENDING", "REFUND_SUCCEEDED", "NO_REFUND"}
    for claim in candidate.confirmedFacts:
        # claim是schemas/case_investigation.py定义的ReportClaim对象，由Pydantic解析而来。
        # claimType/evidenceIds是本项目定义的字段，不是LangChain消息对象的属性。
        kind = claim.claimType
        if (case_type == "REPAIR" and kind in refund_only) or (
            case_type == "RETURN_REFUND" and kind in repair_only
        ):
            raise AppError("REPORT_CLAIM_INVALID", "报告混入了另一类售后流程的结论", 422)
        if kind in seen_types or not set(claim.evidenceIds).issubset(report_ids):
            raise AppError("REPORT_REFERENCE_INVALID", "结论重复或分项引用未被报告完整收录", 422)
        seen_types.add(kind)
        # cited只包含当前这一项结论引用的来源，并按fieldPath建立临时索引。
        # 后面逐字段核对rules，不能用报告其他段落的引用替这项结论补齐依据。
        cited = {}
        for evidence_id in claim.evidenceIds:
            item = evidence[evidence_id]
            cited[item["fieldPath"]] = item
        # items每轮给出“字段名、用途码”。allowedUsages来自Java，表示这份来源允许支持的结论。
        for field, usage in rules[kind].items():
            if field not in cited or usage not in cited[field]["allowedUsages"]:
                raise AppError(
                    "REPORT_REFERENCE_INVALID", "引用字段或允许用途不能支撑这项结论", 422
                )

    # 每句都对但漏掉关键资金结果，仍会误导客服，因此报告必须覆盖对应的资金结论。
    # required_types是必需结论集合；最后检查它是否完全包含在已经见到的seen_types中。
    required_types = {"CASE_TYPE", "HANDLING_STAGE"}
    if case_type == "RETURN_REFUND":
        # 用资金状态查对应结论码。facts["refund.status"]已在check_refund_facts中核验范围。
        refund_claim = {
            "PENDING": "REFUND_PENDING",
            "SUCCEEDED": "REFUND_SUCCEEDED",
            "NOT_CREATED": "NO_REFUND",
        }[facts["refund.status"]]
        required_types.add(refund_claim)
    if not required_types.issubset(seen_types):
        raise AppError("REPORT_CLAIM_MISSING", "报告遗漏了案件类型、办理进度或必要的退款结论", 422)


def check_claim_values(candidate, facts: dict) -> None:
    """检查来源原值真的支持结论，例如false不能被解释为客户已经领取。

    参数: candidate为结构合格且引用已检查的CandidateReport；facts为本轮真实字段原值字典。
    返回: 无；结论与原值相反时抛出异常。
    """
    # 这是项目定义的“结论类型→必须为True的字段”对照表；字段存在但原值False也不能支持结论。
    true_fields = {
        "REPAIR_TEST_PASSED": "handling.testPassed",
        "RETURN_ACCEPTED": "handling.returnAccepted",
        "DEVICE_COLLECTED": "handling.customerCollected",
    }
    for claim in candidate.confirmedFacts:
        kind = claim.claimType
        if kind in true_fields and facts.get(true_fields[kind]) is not True:
            raise AppError(
                "REPORT_CLAIM_INVALID", f"{true_fields[kind]}尚未确认完成，模型结论未获核实", 422
            )
        if kind == "DEVICE_NOT_COLLECTED" and facts.get("handling.customerCollected") is not False:
            raise AppError("REPORT_CLAIM_INVALID", "不能根据缺失或已领取的记录声称未确认领取", 422)
        if kind == "REFUND_PENDING" and facts.get("refund.status") != "PENDING":
            raise AppError("REPORT_CLAIM_INVALID", "退款结论与实际资金结果不一致", 422)
        if kind == "REFUND_SUCCEEDED" and facts.get("refund.status") != "SUCCEEDED":
            raise AppError("REPORT_CLAIM_INVALID", "退款结论与实际资金结果不一致", 422)
        if kind == "NO_REFUND" and facts.get("refund.lookupResult") != "NOT_CREATED":
            raise AppError("REPORT_CLAIM_INVALID", "退款结论与实际资金结果不一致", 422)


def format_verified_report(candidate, facts: dict, case_type: str, stage: str) -> dict:
    """只把已检查的字段和结论组织为页面报告，不在这里增加新的业务判断。

    参数: candidate为已核验的CandidateReport；facts为Java原值字典；
        case_type和stage为已核验类型和阶段，均由validate_report传入。
    返回: 当前进度、逐项事实、未确认事项、下一岗位和可展开的E编号。
    """
    # 这是Python元组解包：把四项按顺序赋给四个局部变量。
    # STAGES在本文件顶部定义；顺序是阶段中文名、动作码、动作说明、处理岗位。
    label, action, action_label, owner = STAGES[stage]
    type_label = "理赔"
    if case_type == "RETURN_REFUND":
        type_label = "退货退款"
    # texts是本方法创建的“结论类型→中文说明”字典。模型选择的结论已核验，中文由可信规则组织。
    texts = {
        "CASE_TYPE": f"本次申请类型为{type_label}。",
        "HANDLING_STAGE": f"实际办理阶段为：{label}。",
        "REPAIR_TEST_PASSED": "GSP复核（质量检查）结果已登记为通过。",
        "RETURN_ACCEPTED": "退回药品的验收结果已登记为接受。",
        "DEVICE_COLLECTED": "已取得药店领取药品的确认记录。",
        "DEVICE_NOT_COLLECTED": "本轮未查到药店领取确认，不能认定药店已经拿回药品。",
        "NO_REFUND": "本次完整查询尚未发现退款请求或退款成功记录。",
    }
    amount = facts.get("refund.amount_fen")
    if type(amount) is int:
        # //是整数除法，%取余数，:02d将分位补足两位；如189905分显示为1899.05元。
        # 用整数除法和余数显示元/分，避免浮点误差；原始金额字段仍保持整数分。
        money = f"{amount // 100}.{amount % 100:02d}元"
        texts["REFUND_PENDING"] = f"原退款请求金额为{money}，当前仍在处理中，尚未确认成功。"
        texts["REFUND_SUCCEEDED"] = f"原渠道已确认本次退款成功，核对金额为{money}。"
    # claims是最终响应中的普通字典列表。候选claim仍是模型对象，取出已核验属性后转为页面字段。
    claims = []
    for claim in candidate.confirmedFacts:
        claims.append(
            {
                "claimType": claim.claimType,
                "text": texts[claim.claimType],
                "evidenceIds": claim.evidenceIds,
            }
        )

    # 汇总的是已确认结论真正使用的引用，不是模型看到的全部事实编号。
    # 候选编号的存在性和分项包含关系已经检查；这里只去重整理，不替模型补证据。
    report_evidence_ids = []
    for claim in claims:
        for evidence_id in claim["evidenceIds"]:
            if evidence_id not in report_evidence_ids:
                report_evidence_ids.append(evidence_id)

    uncertainties = []
    if stage == "REFUND_PENDING":
        uncertainties.append("尚未取得原渠道的退款成功事实，不能据此认定钱款已退回。")
    elif stage == "WAITING_DELIVERY":
        uncertainties.append("复核通过不等于已交付，也不等于药店已经领取。")
    elif stage == "NOT_CREATED":
        uncertainties.append("本次查询尚未发现办理安排，不能推断复核或退款已经开始。")
    elif stage == "RETURN_EXCEPTION":
        uncertainties.append("退回验收存在异常，需按正式业务入口复核，不能由AI跳过。")
    if facts.get("refund.status") == "SUCCEEDED":
        uncertainties.append("渠道已确认退款成功，但本次资料不能证明客户银行卡的实际展示到账时间。")
    summary = f"当前阶段：{label}。下一步由{owner}处理：{action_label}。"
    if stage == "CLOSED":
        summary = "本案已结案，当前没有继续办理的待办。可展开来源核对已发生的事实。"
    # 返回普通字典，由Service第7步装入整个调查结果；这里不写数据库，也不再请求模型。
    return {
        "caseType": case_type,
        "progressCode": stage,
        "progressLabel": label,
        "summary": summary,
        "confirmedFacts": claims,
        "uncertainties": uncertainties,
        "suggestedActionCode": action,
        "suggestedActionLabel": action_label,
        "ownerRole": owner,
        "refundAmountFen": amount,
        "currency": facts.get("refund.currency"),
        "evidenceIds": report_evidence_ids,
    }
