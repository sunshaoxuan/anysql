"""
AnySQL API - SQL 辅助对话。
"""

from __future__ import annotations

from datetime import datetime
import re
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from anysql.core.query_expansion import expand_query_for_metadata
from anysql.core.sql_cleaner import clean_generated_sql, strip_sql_comments
from anysql.core.table_profiles import policy_for_intent, resolve_intent
from anysql.harness.agentic_service import HarnessAgentService
from anysql.logger import logger
from anysql.models.schemas import AnalysisStatus, GeneratedSQL, SQLAssistantRequest, SQLAssistantResponse, SQLLearnRequest
from anysql.storage.pgvector_engine import PGVectorRepository
from anysql.storage.models import MetadataColumn, MetadataTable
from anysql.storage.rag_repository import RagRepository
from anysql.storage.rag_repository import AgentRunRepository
from anysql.storage.repositories import ProductRepository, SQLKnowledgeRepository

router = APIRouter(prefix="/api/assistant", tags=["assistant"])


def _get_app_state():
    from anysql.main import app_state
    return app_state


@router.post("/sql", response_model=SQLAssistantResponse)
async def assist_sql(req: SQLAssistantRequest):
    """
    SQL 专用对话入口。

    先用向量检索找候选，再由 LLM 判断匹配度；高匹配返回已有 SQL。
    低匹配生成草稿，带当前 SQL 时按修正意见改写草稿。草稿必须人工确认后才入库。
    """
    state = _get_app_state()
    config = state["config"]
    storage = state.get("storage")
    if storage and storage.is_database_mode:
        try:
            result = await HarnessAgentService(config, storage, state["llm"], state["agent"], state["pipeline"]).assist_sql(req)
            text = (
                "找到可直接复用的 SQL。"
                if result.mode == "matched"
                else "已根据修正意见改写 SQL。请确认正确后再采纳入库。"
                if result.mode == "revised"
                else "没有足够高匹配的 SQL，已根据多维证据生成草稿。请确认正确后再采纳入库。"
            )
            if result.harness.invalid_reason:
                text = f"已生成草稿，但未通过校验：{result.harness.invalid_reason}"
            if result.harness.knowledge_gap_id and result.mode == "invalid":
                if result.harness.knowledge_gap_status == "proposed":
                    text = "本轮不可用，已找到待审核知识决策包，审核后可重跑。"
                elif result.harness.knowledge_gap_reused:
                    text = "本轮不可用，已复用既有知识补强任务状态。"
                else:
                    text = "本轮不可用，已创建知识补强任务，等待审核后可重跑。"
            elif result.harness.source == "approved_review_pack":
                text = "已使用审核通过的知识决策包生成草稿。请确认正确后再采纳入库。"
            return SQLAssistantResponse(
                product=req.product,
                session_id=req.session_id,
                mode=result.mode,
                message=text,
                matches=result.matches,
                record=result.record,
                learned=result.learned,
                agent_run_id=result.harness.agent_run_id,
                intent_plan=result.harness.intent_plan,
                evidence_bundles=result.harness.evidence_bundles,
                context_budget=result.harness.context_budget,
                retrieval_scores=result.harness.retrieval_scores,
                validation_result=result.harness.validation_result,
                repair_count=result.harness.repair_count,
                llm_call_count=result.harness.llm_call_count,
                invalid_reason=result.harness.invalid_reason,
                source=result.harness.source,
                knowledge_gap_id=result.harness.knowledge_gap_id,
                review_pack=result.harness.review_pack,
                knowledge_gap_status=result.harness.knowledge_gap_status,
                knowledge_gap_progress=result.harness.knowledge_gap_progress,
                knowledge_gap_reused=result.harness.knowledge_gap_reused,
            )
        except Exception as exc:
            # Fall through to the legacy path as a safety net while the harness layer is evolving.
            logger.warning(f"Harness assistant path failed; falling back to legacy path: {type(exc).__name__}: {exc}")
            pass
        with storage.database.session() as session:
            product = ProductRepository(session).get_by_code(req.product)
            if not product:
                raise HTTPException(status_code=404, detail=f"产品不存在: {req.product}")
            config.products[req.product] = ProductRepository(session).to_product_config(product)
            current_sql = req.current_sql
            if not current_sql and req.current_sql_id:
                record = SQLKnowledgeRepository(session).get(req.current_sql_id)
                current_sql = record.statement.raw_sql if record else None
        try:
            pipeline = state["pipeline"]
            if current_sql:
                query_ja = expand_query_for_metadata(req.message)
                with storage.database.session() as search_session:
                    product = ProductRepository(search_session).get_by_code(req.product)
                    vector = PGVectorRepository(search_session, state["llm"], config.llm.embed_model)
                    vector_hits = await vector.search_metadata(query_ja, product.id, 10)
                    text_hits = vector.search_metadata_text(f"{req.message} {query_ja}", product.id, 10)
                    intent_hits = vector.search_metadata_by_intent(req.message, product.id, 8)
                    metadata_hits = _merge_metadata_hits(
                        intent_hits,
                        vector.apply_profile_policy(text_hits, req.message, product.id),
                        vector.apply_profile_policy(vector_hits, req.message, product.id),
                    )
                    metadata_hits = _restrict_intent_tables(metadata_hits, req.message)
                    blocked_profiles = vector.blocked_profiles([*vector_hits, *text_hits], req.message, product.id)
                    intent_name = resolve_intent(req.message)
                generated = await _generate_sql_from_context(
                    state,
                    config,
                    req.product,
                    req.message,
                    query_ja,
                    metadata_hits,
                    [],
                    current_sql=current_sql,
                    allow_aliases=req.use_aliases,
                )
                generated.sql = clean_generated_sql(generated.sql, allow_aliases=req.use_aliases)
                record = pipeline._draft_record(req.product, req.message, generated, allow_aliases=req.use_aliases)
                _attach_profile_snapshot(record, intent_name, metadata_hits, blocked_profiles)
                _apply_intent_sql_template(record, req.message)
                mode, matches, learned = "revised", [], False
            else:
                query_ja = expand_query_for_metadata(req.message)
                with storage.database.session() as search_session:
                    product = ProductRepository(search_session).get_by_code(req.product)
                    vector = PGVectorRepository(search_session, state["llm"], config.llm.embed_model)
                    candidates = await vector.search(query_ja, req.product, req.top_k)
                    vector_hits = await vector.search_metadata(query_ja, product.id, 8)
                    text_hits = vector.search_metadata_text(f"{req.message} {query_ja}", product.id, 10)
                    intent_hits = vector.search_metadata_by_intent(req.message, product.id, 8)
                    metadata_hits = _merge_metadata_hits(
                        intent_hits,
                        vector.apply_profile_policy(text_hits, req.message, product.id),
                        vector.apply_profile_policy(vector_hits, req.message, product.id),
                    )
                    metadata_hits = _restrict_intent_tables(metadata_hits, req.message)
                    blocked_profiles = vector.blocked_profiles([*vector_hits, *text_hits], req.message, product.id)
                    intent_name = resolve_intent(req.message)
                top_vector_score = max((item.score for item in candidates), default=0.0)
                matches = []
                if top_vector_score >= max(0.68, req.match_threshold - 0.08):
                    matches = await pipeline._llm_match_candidates(req.product, f"{req.message}\n检索扩展: {query_ja}", candidates)
                best = matches[0] if matches else None
                if best and best.llm_score >= req.match_threshold:
                    with storage.database.session() as record_session:
                        record = SQLKnowledgeRepository(record_session).get(best.sql_id)
                        if record:
                            record.statement.product = req.product
                    mode, learned = "matched", False
                else:
                    relevant_candidates = [
                        item for item in candidates
                        if any(m.sql_id == item.sql_id and m.llm_score >= 0.55 for m in matches)
                    ]
                    generated = await _generate_sql_from_context(
                        state,
                        config,
                        req.product,
                        req.message,
                        query_ja,
                        metadata_hits,
                        relevant_candidates,
                        allow_aliases=req.use_aliases,
                    )
                    generated.sql = clean_generated_sql(generated.sql, allow_aliases=req.use_aliases)
                    record = pipeline._draft_record(req.product, req.message, generated, allow_aliases=req.use_aliases)
                    _attach_profile_snapshot(record, intent_name, metadata_hits, blocked_profiles)
                    _apply_intent_sql_template(record, req.message)
                    mode, learned = "generated", False
            with storage.database.session() as session:
                product = ProductRepository(session).get_by_code(req.product)
                if mode != "matched":
                    _repair_unknown_columns(session, product.id, record)
                    _attach_column_validation(session, product.id, record)
                    SQLKnowledgeRepository(session).save_draft(product.id, req.message, record, req.session_id)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e)) from e
        text = "找到可直接复用的 SQL。" if mode == "matched" else "已根据修正意见改写 SQL。请确认正确后再采纳入库。" if mode == "revised" else "没有足够高匹配的 SQL，已根据 Metadata 和既有知识生成草稿。请确认正确后再采纳入库。"
        return SQLAssistantResponse(product=req.product, session_id=req.session_id, mode=mode, message=text, matches=matches, record=record, learned=learned)
    if req.product not in config.products:
        raise HTTPException(status_code=404, detail=f"产品不存在: {req.product}")

    current_sql = req.current_sql
    if not current_sql and req.current_sql_id:
        from anysql.harness.tasks import load_all_records

        pcfg = config.products[req.product]
        for record in load_all_records(pcfg.desc_dir):
            if record.statement.id == req.current_sql_id:
                current_sql = record.statement.raw_sql
                break

    try:
        mode, record, matches, learned = await state["pipeline"].assist_sql(
            product_id=req.product,
            message=req.message,
            current_sql=current_sql,
            top_k=req.top_k,
            match_threshold=req.match_threshold,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e

    if mode == "matched":
        text = "找到可直接复用的 SQL。"
    elif mode == "revised":
        text = "已根据修正意见改写 SQL。请确认正确后再采纳入库。"
    else:
        text = "没有足够高匹配的 SQL，已根据 Metadata 和既有知识生成草稿。请确认正确后再采纳入库。"

    return SQLAssistantResponse(
        product=req.product,
        session_id=req.session_id,
        mode=mode,
        message=text,
        matches=matches,
        record=record,
        learned=learned,
    )


@router.post("/learn")
async def learn_sql(req: SQLLearnRequest):
    """人工确认 SQL 正确后，纳入知识库。"""
    state = _get_app_state()
    config = state["config"]
    storage = state.get("storage")
    if storage and storage.is_database_mode:
        with storage.database.session() as session:
            product = ProductRepository(session).get_by_code(req.product)
            if not product:
                raise HTTPException(status_code=404, detail=f"产品不存在: {req.product}")
            config.products[req.product] = ProductRepository(session).to_product_config(product)
        generated = GeneratedSQL(
            sql=req.sql,
            summary=req.summary,
            business_meaning=req.business_meaning,
            usage_guide=req.usage_guide,
            parameters=req.parameters,
            tables=req.tables,
        )
        try:
            record = state["pipeline"]._draft_record(req.product, req.requirement, generated)
            record.statement.id = f"{req.product}_accepted_{uuid4().hex[:12]}"
            record.statement.source_file = "accepted"
            record.status = AnalysisStatus.SUCCESS
            record.analyzed_at = datetime.now()
            with storage.database.session() as session:
                product = ProductRepository(session).get_by_code(req.product)
                if record.metadata_snapshot.get("validation_warnings"):
                    raise HTTPException(status_code=400, detail="invalid draft cannot be learned")
                SQLKnowledgeRepository(session).accept_generated(product.id, req.requirement, record)
                await PGVectorRepository(session, state["llm"], config.llm.embed_model).index_records([record], product.id)
                rag = RagRepository(session)
                rag.upsert_accepted_sql_nodes(product.id, record, req.requirement, run_id=None)
                await rag.index_nodes(product.id, state["llm"], config.llm.embed_model, facets={"sql_intent", "sql_structure", "predicate_pattern", "feedback_node"})
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e)) from e
        return {"status": "learned", "learned": True, "accepted": True, "source": "metadata_generated", "rag_indexed": True, "record": record.model_dump(mode="json")}
    if req.product not in config.products:
        raise HTTPException(status_code=404, detail=f"产品不存在: {req.product}")

    generated = GeneratedSQL(
        sql=req.sql,
        summary=req.summary,
        business_meaning=req.business_meaning,
        usage_guide=req.usage_guide,
        parameters=req.parameters,
        tables=req.tables,
    )
    try:
        record = await state["pipeline"].learn_confirmed_sql(
            product_id=req.product,
            requirement=req.requirement,
            generated=generated,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    return {"status": "learned", "record": record.model_dump(mode="json")}


@router.get("/runs/{run_id}")
async def get_agent_run(run_id: str):
    state = _get_app_state()
    storage = state.get("storage")
    if not (storage and storage.is_database_mode):
        raise HTTPException(status_code=400, detail="agent runs require database mode")
    with storage.database.session() as session:
        run = AgentRunRepository(session).get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail=f"agent run not found: {run_id}")
        return run


def _merge_metadata_hits(primary: list[dict], secondary: list[dict], intent: list[dict] | None = None) -> list[dict]:
    merged: list[dict] = []
    seen: set[str] = set()
    for item in [*primary, *secondary, *(intent or [])]:
        table = str(item.get("table") or item.get("id") or "").upper()
        if table and table not in seen:
            seen.add(table)
            merged.append(item)
    return sorted(merged, key=lambda item: float(item.get("score") or 0), reverse=True)[:12]


def _restrict_intent_tables(metadata_hits: list[dict], requirement: str) -> list[dict]:
    intent = resolve_intent(requirement)
    text = requirement or ""
    if intent == "transfer_records":
        preferred = {"DKIDO_R", "DKIDO"}
        if any(word in text for word in ("非常勤", "非職", "非职", "パート", "part-time", "parttime")):
            preferred.update({"DHJKIDO_R", "DHJKIDO"})
        restricted = [item for item in metadata_hits if str(item.get("table", "")).upper() in preferred]
        if restricted:
            return restricted[:4]
    if intent == "employee_basic_name":
        preferred = {"DJND0110", "MAST_EMPLOYEES", "MAST_EMPLOYEES2"}
        restricted = [item for item in metadata_hits if str(item.get("table", "")).upper() in preferred]
        if restricted:
            return restricted[:3]
    if intent == "transfer_check_log":
        restricted = [item for item in metadata_hits if str(item.get("table", "")).upper() == "XCIDOCHKLOG"]
        if restricted:
            return restricted[:1]
    return metadata_hits


def _apply_intent_sql_template(record, requirement: str) -> None:
    intent = resolve_intent(requirement)
    text = requirement or ""
    if intent != "transfer_records":
        return
    if not any(word in text.lower() for word in ("所有", "全部", "全件", "すべて", "all")):
        return
    table = "DKIDO"
    if any(word in text for word in ("履歴", "历史", "歷史", "累積")) or not any(word in text for word in ("当前", "現在", "未累積")):
        table = "DKIDO_R"
    if any(word in text for word in ("非常勤", "非職", "非职", "パート", "part-time", "parttime")):
        table = "DHJKIDO_R" if table.endswith("_R") else "DHJKIDO"
    record.statement.raw_sql = (
        "-- AnySQL: 異動履歴を取得します。\n"
        "-- 条件: 必要に応じて職員番号や氏名のWHERE条件を追加してください。\n"
        f"SELECT *\nFROM {table};"
    )
    record.statement.tables = [table]


def _attach_profile_snapshot(record, intent_name: str, metadata_hits: list[dict], blocked_profiles: list[dict]) -> None:
    policy = policy_for_intent(intent_name)
    selected_profiles = [item.get("profile") for item in metadata_hits if item.get("profile")]
    warnings = []
    if policy:
        used = {table.upper() for table in record.statement.tables}
        selected = {str(profile.get("table_name", "")).upper(): profile for profile in selected_profiles}
        blocked = {str(profile.get("table_name", "")).upper(): profile for profile in blocked_profiles}
        for table in used:
            profile = selected.get(table)
            if profile and profile.get("role") in policy.blocked_roles:
                warnings.append(f"{table} role={profile.get('role')} is blocked for intent={intent_name}")
            elif table in blocked:
                warnings.append(f"{table} role={blocked[table].get('role')} is blocked for intent={intent_name}")
            elif table not in selected:
                warnings.append(f"{table} was not in the allowed table candidates for intent={intent_name}")
    record.metadata_snapshot = {
        **(record.metadata_snapshot or {}),
        "intent": intent_name,
        "selected_table_profiles": selected_profiles,
        "blocked_table_profiles": blocked_profiles,
        "validation_warnings": warnings,
    }


def _attach_column_validation(session, product_id: str, record) -> None:
    tables = [table.upper() for table in record.statement.tables]
    if not tables:
        return
    allowed: set[str] = set()
    for table_name in tables:
        table = session.scalar(select(MetadataTable).where(MetadataTable.product_id == product_id, MetadataTable.table_name == table_name))
        if table:
            allowed.update(
                col.column_name.upper()
                for col in session.scalars(select(MetadataColumn).where(MetadataColumn.metadata_table_id == table.id))
            )
    if not allowed:
        return
    keywords = {
        "SELECT", "FROM", "WHERE", "AND", "OR", "LIKE", "BETWEEN", "IN", "IS", "NULL", "NOT", "ORDER", "BY",
        "GROUP", "HAVING", "UNION", "ALL", "DISTINCT", "AS", "ON", "JOIN", "INNER", "LEFT", "RIGHT", "TO_DATE",
        "ASC", "DESC",
    }
    sql = re.sub(r":[A-Za-z_][A-Za-z0-9_]*|:[0-9]+", "", strip_sql_comments(record.statement.raw_sql))
    identifiers = {
        token.upper()
        for token in re.findall(r"\b[A-Za-z_][A-Za-z0-9_$#]*\b", sql)
        if token.upper() not in keywords and token.upper() not in tables and not token.startswith("_")
    }
    unknown = sorted(token for token in identifiers if token not in allowed)
    if unknown:
        snapshot = record.metadata_snapshot or {}
        warnings = list(snapshot.get("validation_warnings") or [])
        warnings.append(f"Unknown columns for selected metadata: {', '.join(unknown[:8])}")
        snapshot["validation_warnings"] = warnings
        record.metadata_snapshot = snapshot


def _repair_unknown_columns(session, product_id: str, record) -> None:
    tables = [table.upper() for table in record.statement.tables]
    if not tables:
        return
    allowed: set[str] = set()
    for table_name in tables:
        table = session.scalar(select(MetadataTable).where(MetadataTable.product_id == product_id, MetadataTable.table_name == table_name))
        if table:
            allowed.update(
                col.column_name.upper()
                for col in session.scalars(select(MetadataColumn).where(MetadataColumn.metadata_table_id == table.id))
            )
    if not allowed:
        return
    sql = record.statement.raw_sql
    replacements: dict[str, str] = {}
    for token in set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_$#]*\b", strip_sql_comments(sql))):
        upper = token.upper()
        if upper in allowed or upper in tables:
            continue
        match = _best_column_repair(upper, allowed)
        if match:
            replacements[upper] = match
    for old, new in replacements.items():
        sql = re.sub(rf"\b{re.escape(old)}\b", new, sql, flags=re.IGNORECASE)
    if replacements:
        record.statement.raw_sql = sql


def _best_column_repair(token: str, allowed: set[str]) -> str | None:
    suffix_matches = sorted(col for col in allowed if col.endswith(f"_{token}") or col.endswith(token))
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    known_synonyms = {
        "HTREINGB_DTE": ("DHTREINGB_DTE",),
        "IDO_CDE": ("NNMN_IDO_CDE", "KYU_IDO_CDE", "GOHO_IDO_CDE"),
        "IDO_NME": ("NNMN_IDO_NME", "KYU_IDO_NME", "GOHO_IDO_NME"),
        "ERRMSG": ("CMSG",),
        "ERROR_MSG": ("CMSG",),
        "CERRWRN_MSG": ("CMSG",),
        "MESSAGE": ("CMSG",),
        "MSG": ("CMSG",),
        "ERROR_CODE": ("NMSGSHUB",),
        "NERRWRN_FLG": ("NMSGSHUB",),
    }
    for candidate in known_synonyms.get(token, ()):
        if candidate in allowed:
            return candidate
    return None


async def _generate_sql_from_context(
    state,
    config,
    product_code: str,
    requirement: str,
    query_ja: str,
    metadata_hits: list[dict],
    candidates,
    current_sql: str | None = None,
    allow_aliases: bool = False,
) -> GeneratedSQL:
    examples = [
        f"- {item.summary}\n  SQL: {item.raw_sql}\n  Context: {' / '.join(item.business_context)}"
        for item in candidates
    ]
    product_rules = config.products[product_code].rules.strip() or "No product-specific rules."
    metadata_context = "\n\n".join(
        f"- {m['table']} score={m['score']}\n{m['document']}"
        for m in metadata_hits
    ) or "No metadata hits."
    allowed_tables = ", ".join(dict.fromkeys(str(m.get("table", "")).upper() for m in metadata_hits if m.get("table"))) or "No allowed tables."
    domain_hint = _domain_hint(requirement)
    profile_rule = _profile_rule(requirement)
    alias_rule = "SELECT 列别名不要生成。" if not allow_aliases else "SELECT 列别名如确实需要只能使用 ASCII，禁止中文/日文别名。"
    revise_block = f"\n当前 SQL（只能作为上一轮错误草稿参考，不得盲目保留错误表名）:\n{current_sql}\n" if current_sql else ""
    prompt = f"""你要为产品 {product_code} 生成或修正一段满足业务需求的 Oracle SQL。

业务需求:
{requirement}
{revise_block}
日文检索意图（元数据语言）:
{query_ja}

产品规则（必须遵守）:
{product_rules}

可用 Metadata 候选（只允许使用这些候选里的表和字段；如果无法确定，返回最保守的候选并在 assumptions 说明）:
{metadata_context}

允许使用的表名:
{allowed_tables}

本次需求的表选择约束:
{domain_hint}

表角色约束:
{profile_rule}

相似SQL知识:
{chr(10).join(examples) if examples else "No similar SQL knowledge found."}

硬性要求:
1. 不得编造 Metadata 中不存在的表名或字段名。
2. 中文“员工/职员/社員”通常对应 職員番号/社員番号；“姓名/姓/名字”通常优先匹配 氏名/漢字氏名/CNAMEKNJ。
3. 不能做字符串严格匹配式决策。表和字段必须来自候选，但要根据向量分数、模糊文本分数、字段注释、表注释和用户意图综合判断。
4. 如果按姓名查询，优先评估 Metadata 中带 氏名/漢字氏名/カナ氏名 注释的字段；不要只因为字段名或表名完全匹配才选中。
5. 必须保留用户的过滤语义：如果用户说“姓/姓名/氏名/名字”，WHERE 条件必须作用在姓名类字段上，使用 LIKE 或可参数化的前方/部分一致；不得改写成员工编号、职员编号或其他代码字段。
6. SQL 必须是可直接执行的 Oracle SQL，不能出现 HTML 实体、反斜杠转义、Markdown、JSON 字符串转义。
7. SQL 字符串字面量必须直接使用单引号，并保留用户输入的实际值；不要照抄示例值。
8. SQL 注释只能使用日语；禁止中文注释。{alias_rule}
9. 在 SQL 开头生成 1-2 行 -- 注释，说明用途和参数。
10. 绑定参数名只能使用 ASCII 字母、数字和下划线，例如 :employee_no，禁止中文/日文参数名。
11. 输出 JSON，字段必须符合 GeneratedSQL schema。
"""
    return await state["agent"].execute_task(prompt, GeneratedSQL)


def _domain_hint(requirement: str) -> str:
    text = requirement or ""
    asks_basic_employee = any(word in text for word in ("基本情况", "基本信息", "基本資料", "基本情報")) and any(
        word in text for word in ("员工", "職員", "社員", "姓", "姓名", "氏名")
    )
    if asks_basic_employee:
        return "本次看起来是员工/职员基本信息查询。请让 LLM 在候选表中综合判断最贴近“基本情報/給与基本情報/氏名/職員番号”的表和字段，禁止硬编码固定表。"
    if resolve_intent(text) == "part_time_employee_hire_date":
        return "本次是非常勤職員的入职/任用日期查询。优先使用 DJND3001，日期字段优先 NINYO_DTE/DNINYO_DTE，姓名字段优先 CNAMEKNJ/CNAMEKNA，禁止 DKIDO/DHJKIDO/log/work/IF。"
    if resolve_intent(text) == "transfer_records":
        return "本次是异动记录查询。普通异动记录优先使用 DKIDO_R / DKIDO；只有用户明确要求非常勤/非职时才使用 DHJKIDO_R / DHJKIDO。"
    if resolve_intent(text) == "transfer_check_log":
        return "本次是异动检查日志/错误消息查询，可以使用 XCIDOCHKLOG。"
    return "按向量候选、模糊文本候选和业务意图综合选择最贴近的表字段；不要被低匹配 SQL 示例带偏。"


def _profile_rule(requirement: str) -> str:
    intent = resolve_intent(requirement)
    if intent == "transfer_records":
        return "业务查询不得使用 log/work/if_staging/backup 表。XCIDOCHKLOG 只能用于异动检查日志/错误消息，不得用于普通异动记录。"
    if intent == "transfer_check_log":
        return "本意图允许 log 表；优先使用 XCIDOCHKLOG。"
    if intent == "employee_basic_name":
        return "基本信息查询只允许 master 表。不得使用給与/ワーク/IF/log/backup 表。"
    if intent == "part_time_employee_hire_date":
        return "非常勤職員入职/任用日期查询只允许 employee/master 表，优先 DJND3001；不得使用異動、log、work、IF、backup 表。"
    return "未知意图下避免使用 log/work/if_staging/backup 表，除非用户明确要求日志、检查、接口或临时数据。"
