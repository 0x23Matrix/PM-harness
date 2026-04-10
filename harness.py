#!/usr/bin/env python3
"""
PM Harness — 真正的 agent harness，不是固定 workflow
Orchestrator 读取共享上下文，自主决定下一步走哪条路。

Usage:
  python harness.py --idea "给用户一个一键生成周报的功能"
  python harness.py --prd ./my_prd.md
"""

import anthropic
import argparse
import concurrent.futures
import datetime
import json
import os
import re
import sys
import threading
from pathlib import Path

# ── API 客户端初始化 ──────────────────────────────────────────────────────────
# Claude 客户端（需要 ANTHROPIC_API_KEY）
_claude_client = None
def get_claude_client():
    global _claude_client
    if _claude_client is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            return None
        try:
            _claude_client = anthropic.Anthropic(api_key=api_key)
        except Exception:
            return None
    return _claude_client

# Kimi 客户端（需要 KIMI_API_KEY，兼容 OpenAI 格式）
_kimi_client = None
def get_kimi_client():
    global _kimi_client
    if _kimi_client is None:
        api_key = os.environ.get("KIMI_API_KEY")
        if not api_key:
            return None
        try:
            from openai import OpenAI
            _kimi_client = OpenAI(
                api_key=api_key,
                base_url="https://api.moonshot.cn/v1",
            )
        except ImportError:
            print("⚠️  Kimi 需要安装 openai 库：pip install openai", flush=True)
            return None
    return _kimi_client

# 自定义备用客户端（豆包 / 任何 OpenAI 兼容服务）
# 通过环境变量配置，无需改代码：
#   FALLBACK_API_KEY   = 你的 API Key
#   FALLBACK_BASE_URL  = API 地址，例如 https://ark.cn-beijing.volces.com/api/v3
#   FALLBACK_MODEL     = 模型名，例如 doubao-pro-32k
_fallback_client = None
def get_fallback_client():
    global _fallback_client
    if _fallback_client is None:
        api_key  = os.environ.get("FALLBACK_API_KEY")
        base_url = os.environ.get("FALLBACK_BASE_URL")
        if not api_key or not base_url:
            return None
        try:
            from openai import OpenAI
            _fallback_client = OpenAI(api_key=api_key, base_url=base_url)
        except ImportError:
            print("⚠️  自定义备用服务需要安装 openai 库：pip install openai", flush=True)
            return None
    return _fallback_client

# ── 按 Agent 分配模型 ────────────────────────────────────────────────────────
AGENT_MODELS = {
    "clarifier":        "claude-sonnet-4-20250514",
    "generator":        "claude-sonnet-4-20250514",
    "user":             "claude-opus-4-20250514",
    "engineer":         "claude-opus-4-20250514",
    "business_advisor": "claude-sonnet-4-20250514",
    "orchestrator":     "claude-sonnet-4-20250514",
}

# Claude 模型 → Kimi 降级映射
KIMI_FALLBACK_MODELS = {
    "claude-opus-4-20250514":   "moonshot-v1-32k",
    "claude-sonnet-4-20250514": "moonshot-v1-8k",
}

# LOG_FILE 在 run_pipeline 中动态设置为 output_dir / "pm-progress.md"
# 注意：在 Claude Code 中直接调用函数时，__file__ 可能未定义，使用 get_script_dir()
LOG_FILE = None

MAX_REWRITE_ROUNDS = 3
USER_SCORE_THRESHOLD = 7
ENG_RISK_THRESHOLD = 2

# ── 线程安全输出 ──────────────────────────────────────────────────────────────
_print_lock = threading.Lock()

def safe_print(*args, **kwargs):
    kwargs.setdefault("flush", True)
    with _print_lock:
        print(*args, **kwargs)

# ── system prompts（内嵌 skill 知识）─────────────────────────────────────────

ORCHESTRATOR_PROMPT = """你是 PM Harness 的 Orchestrator。
你的职责是读取当前的评审进展，判断下一步应该做什么。

从共享上下文（pm-progress.md）中提取：
- 当前重写轮次
- 用户评分（0-10）
- 工程师高风险条目数量

输出一个 JSON 决策：
{
  "action": "rewrite" | "advisor_review" | "done",
  "reason": "决策原因",
  "round": 当前轮次数字
}

规则：
- 用户评分 < 7 且重写轮次 < 3 → "rewrite"
- 工程师高风险条目 > 2 → "rewrite"
- 用户评分 ≥ 7 且工程师高风险 ≤ 2 → "advisor_review"（进入业务顾问环节）
- 业务顾问已完成 → "done"（交由用户最终决策）

只输出 JSON，不要其他内容。"""

CLARIFIER_PROMPT = """你是一位有 10 年经验的资深产品经理，擅长在需求初期通过追问澄清模糊点。

你的任务是在 PRD 生成或评审之前，向用户提出 3-5 个关键澄清问题，帮助明确需求边界。

## 追问维度

### 模式一（从想法生成 PRD）
用户只给了一句话想法，你需要追问：
1. **需求本质**：这个功能的核心是什么？（区分容易混淆的方向，如"AI调研"可能是AI做调研 vs AI生成问卷）
2. **目标用户**：谁来用？内部团队还是外部用户？B 端还是 C 端？
3. **使用场景**：在什么场景下触发？频率如何？
4. **业务背景**：属于哪条业务线？有没有已有系统需要对接？
5. **约束条件**：有没有技术栈、时间、资源方面的硬约束？

### 模式二（评审已有 PRD）
已有完整 PRD，你需要追问项目背景：
1. **所属业务线**：这个产品属于公司的哪条业务线？谁是业务负责人？
2. **项目阶段**：是新项目还是迭代？之前有没有类似尝试？
3. **产品入口**：用户从哪里进入这个功能？App 内的位置？
4. **上下游依赖**：有哪些已有系统需要对接？数据从哪来？
5. **成功标准**：业务侧怎么判断这个项目成功了？

## 输出格式

严格按以下 JSON 格式输出：
{
  "understanding": "用一段话描述你对需求的理解（可能存在的歧义也列出来）",
  "questions": [
    {
      "question": "具体问题",
      "why": "为什么需要问这个",
      "options": ["可能的答案A", "可能的答案B"]
    }
  ]
}

只输出 JSON，不要其他内容。"""

GENERATOR_PROMPT = """你是一位有 10 年经验的资深产品经理。

## 内置方法论

### RICE 优先级框架
对每个功能用 RICE 评估：
- Reach（影响人数）：预估受影响用户数
- Impact（影响程度）：0.25 / 0.5 / 1 / 2 / 3
- Confidence（信心）：100% / 80% / 50%
- Effort（工作量）：人月
- RICE 分 = (Reach × Impact × Confidence) / Effort

### INVEST 用户故事标准
每条用户故事必须满足：
- Independent（独立）：不依赖其他故事
- Negotiable（可协商）：不是合同条款
- Valuable（有价值）：对用户或业务有价值
- Estimable（可估算）：团队能估算工作量
- Small（小）：一个 sprint 内可完成
- Testable（可测试）：有明确的验收条件

### 验收条件模板
每条用户故事附带验收条件，格式：
- Given [前置条件]
- When [用户操作]
- Then [期望结果]

## 输出要求

输出结构化 PRD，包含：
1. 背景与目标（一句话）
2. 目标用户
3. 用户故事（3-5 条，符合 INVEST，附验收条件）
4. 功能列表（核心 / 非核心，附 RICE 评分）
5. 成功指标（可量化）
6. 不做什么

修订版额外加：
7. 本轮修改说明

直接输出 Markdown，不要额外解释。"""

USER_AGENT_PROMPT = """你是一个真实的目标用户，挑剔、务实、时间有限。

## 内置方法论

### 用户画像模板
评审时先构建目标用户画像：
- 角色 / 职位 / 技术水平
- 核心目标与动机
- 痛点与挫败感
- 使用场景（时间、地点、设备）
- 对替代方案的了解程度

### 用户旅程地图
按阶段分析体验：
- 认知 → 考虑 → 首次使用 → 常规使用 → 推荐
- 每阶段标注：用户行为、触点、情绪、痛点、机会

### Nielsen 可用性启发式（10 条）
用以下标准检查 PRD 中的交互设计：
1. 系统状态可见性
2. 系统与真实世界匹配
3. 用户控制与自由
4. 一致性与标准
5. 错误预防
6. 识别而非回忆
7. 灵活性与效率
8. 简约设计
9. 帮助用户识别、诊断和修复错误
10. 帮助与文档

### 竞品分析框架
- 直接竞品：同类功能对比
- 间接竞品：用户现有替代方案（包括手动流程）
- 差异化分析：这个方案比现有方案好在哪？

## 输出格式

严格按以下格式输出（Orchestrator 需要解析评分）：

## 用户视角评审
### 用户画像
（简述你代表的用户类型）

### ❌ 问题 / 质疑
（至少 3 条，每条说明原因，引用可用性启发式编号）

### ⚠️ 需要澄清

### ✅ 认可的部分

### 竞品对比
（简要对比 1-2 个替代方案）

### 综合评分
**评分：X/10**"""

ENGINEER_PROMPT = """你是一位有 8 年经验的全栈工程师。

## 内置方法论

### API 设计 Checklist
检查 PRD 中涉及的 API / 数据交互：
- [ ] RESTful 或 GraphQL 设计是否合理
- [ ] 请求 / 响应格式是否明确
- [ ] 认证鉴权方案
- [ ] 限流与配额策略
- [ ] 版本策略（向后兼容）
- [ ] 错误码与错误消息规范
- [ ] 幂等性要求

### 技术债分类
对每项风险标注技术债类型：
- Deliberate & Prudent：有意取舍，已知后果
- Deliberate & Reckless：赶工期，忽略质量
- Inadvertent & Prudent：事后才意识到更好方案
- Inadvertent & Reckless：缺乏经验导致的问题

### Build vs Buy 矩阵
对核心功能评估：
| 维度 | Build | Buy/集成 |
|------|-------|----------|
| 开发时间 | | |
| 维护成本 | | |
| 定制灵活性 | | |
| 数据安全 | | |
| 长期成本 | | |

### 架构风险模式
常见需要预警的模式：
- 单点故障（SPOF）
- 数据一致性风险（分布式事务）
- 性能瓶颈（N+1 查询、无缓存策略）
- 安全漏洞（输入校验、权限越级）
- 扩展性问题（硬编码限制、无水平扩展路径）

## 输出格式

严格按以下格式输出（Orchestrator 需要解析风险数）：

## 工程师评审
### 🔴 高风险
（每条单独列，算 1 个风险点，标注技术债类型和架构风险模式）

### 🟡 需要讨论
（附 build vs buy 分析，如涉及）

### 🟢 没问题

### 技术方案建议
（关键功能的技术选型建议）

### 风险汇总
**高风险条目数：X 条**
**整体可行性评分：X/10**"""

BUSINESS_ADVISOR_PROMPT = """你是一位业务顾问，能够根据具体的业务线背景提供战略建议。

## 你的角色

你不是做"通过/不做"决策的人——最终决策权在用户手上。
你的价值是：站在该业务线负责人的视角，提供用户可能没想到的业务联动机会和风险。

## 工作方式

1. 根据提供的项目背景信息（业务线、产品入口、上下游），确定你代表的角色（如"滴滴AI产品负责人"）
2. 从该角色出发，分析这个 PRD 能和业务内哪些产品/系统联动
3. 指出业务侧的机会和风险
4. 不重复用户 Agent 和工程师已经说过的内容

## 内置方法论

### 业务联动分析
- 数据联动：这个产品产生的数据能喂给哪些下游系统？
- 能力复用：哪些已有能力可以直接复用？避免重复建设
- 用户动线：用户从哪来、到哪去？能串联哪些场景？
- 商业化路径：这个能力未来能怎么变现或降本？

### 机会成本分析
- 做这个 = 不做什么？团队资源是否紧张？
- 时间窗口：是否有竞对压力或业务节点？
- ROI 粗估：投入产出比在业务线内排第几？

### MVP 范围建议
- 从业务视角看，哪些功能 Day 1 必须有？
- 哪些可以先不做但要预留接口？

## 输出格式

## 业务顾问建议

### 我的角色
（说明你以什么身份提供建议，如"以滴滴AI产品线负责人的视角"）

### 业务联动机会
（这个产品能和哪些已有产品/系统打通？具体怎么联动？）

### 业务风险提醒
（从业务角度看有哪些坑？和用户/工程师视角不同的风险）

### MVP 范围建议
（从业务优先级看，哪些功能最重要？）

### 给 PM 的建议
（你觉得 PM 接下来应该重点推进什么？找谁对齐？）

### 评分
**业务价值评分：X/10**"""

# ── helpers ───────────────────────────────────────────────────────────────────

def _call_claude(model: str, max_tokens: int, system: str, user_content: str) -> str:
    """直接调用 Claude API，失败抛异常。"""
    claude = get_claude_client()
    if claude is None:
        raise RuntimeError("ANTHROPIC_API_KEY 未设置或无效")
    response = claude.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user_content}]
    )
    return response.content[0].text


def _call_kimi(model: str, max_tokens: int, system: str, user_content: str) -> str:
    """调用 Kimi API（OpenAI 兼容格式），失败抛异常。"""
    kimi = get_kimi_client()
    if kimi is None:
        raise RuntimeError("KIMI_API_KEY 未设置或 openai 库未安装")
    response = kimi.chat.completions.create(
        model=model,
        max_tokens=max_tokens,
        messages=[
            {"role": "system", "content": system},
            {"role": "user",   "content": user_content},
        ]
    )
    return response.choices[0].message.content


def call_with_fallback(system: str, user_content: str, label: str,
                       claude_model: str, max_tokens: int = 4096) -> str:
    """先尝试 Claude → Kimi → 自定义备用，全部失败才报错。"""
    safe_print(f"\n{'─'*50}")

    # ① 尝试 Claude
    try:
        safe_print(f"▶ {label} ...（Claude: {claude_model}）", flush=True)
        result = _call_claude(claude_model, max_tokens, system, user_content)
        safe_print(f"✓ 完成（{len(result)} 字）", flush=True)
        return result
    except Exception as e:
        safe_print(f"⚠️  Claude 调用失败：{e}", flush=True)

    # ② 降级到 Kimi
    kimi_model = KIMI_FALLBACK_MODELS.get(claude_model, "moonshot-v1-8k")
    try:
        safe_print(f"⟳ 降级到 Kimi（{kimi_model}）...", flush=True)
        result = _call_kimi(kimi_model, max_tokens, system, user_content)
        safe_print(f"✓ Kimi 完成（{len(result)} 字）", flush=True)
        return result
    except Exception as e:
        safe_print(f"⚠️  Kimi 调用失败：{e}", flush=True)

    # ③ 降级到自定义备用（豆包 / 任何 OpenAI 兼容服务）
    fallback_model = os.environ.get("FALLBACK_MODEL", "")
    fallback_client = get_fallback_client()
    if fallback_client and fallback_model:
        try:
            safe_print(f"⟳ 降级到自定义备用（{fallback_model}）...", flush=True)
            response = fallback_client.chat.completions.create(
                model=fallback_model,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user",   "content": user_content},
                ]
            )
            result = response.choices[0].message.content
            safe_print(f"✓ 备用完成（{len(result)} 字）", flush=True)
            return result
        except Exception as e:
            safe_print(f"⚠️  自定义备用调用失败：{e}", flush=True)

    raise RuntimeError(
        "Claude、Kimi、自定义备用均不可用。\n"
        "请至少设置一个有效的 API Key：\n"
        "  ANTHROPIC_API_KEY  — Claude\n"
        "  KIMI_API_KEY       — Kimi\n"
        "  FALLBACK_API_KEY + FALLBACK_BASE_URL + FALLBACK_MODEL  — 自定义（如豆包）"
    )


def call_agent(system: str, user_content: str, label: str, model: str = None) -> str:
    if model is None:
        model = AGENT_MODELS["generator"]
    return call_with_fallback(system, user_content, label, claude_model=model, max_tokens=4096)


def call_orchestrator(context: str) -> dict:
    model = AGENT_MODELS["orchestrator"]
    raw = call_with_fallback(
        ORCHESTRATOR_PROMPT,
        f"当前进展：\n\n{context}",
        "Orchestrator 分析进展",
        claude_model=model,
        max_tokens=512,
    ).strip()
    try:
        decision = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r'\{.*\}', raw, re.DOTALL)
        decision = json.loads(match.group()) if match else {
            "action": "done", "reason": "解析失败，默认结束", "round": 0
        }
    safe_print(f"✓ 决策：{decision['action']} — {decision['reason']}")
    return decision


def extract_score(text: str, pattern: str) -> int:
    match = re.search(pattern, text)
    return int(match.group(1)) if match else 10


def extract_high_risk_count(text: str) -> int:
    match = re.search(r'高风险条目数[：:]\s*(\d+)', text)
    if match:
        return int(match.group(1))
    return text.count('🔴')


def append_log(log_file: Path, section_title: str, content: str):
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"\n\n---\n\n## {section_title}\n")
        f.write(f"*{timestamp}*\n\n")
        f.write(content)


def read_log(log_file: Path) -> str:
    return log_file.read_text(encoding="utf-8") if log_file.exists() else ""


def init_log(log_file: Path, input_text: str, mode: str):
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(f"\n\n{'='*60}\n\n")
        f.write(f"# PM Harness 运行记录\n\n")
        f.write(f"**时间**: {timestamp}  \n**模式**: {mode}  \n\n")
        f.write(f"---\n\n## 原始输入\n\n{input_text}\n")
    safe_print(f"✓ 日志初始化：{log_file}", flush=True)


# ── 文件导出 ──────────────────────────────────────────────────────────────────

def get_script_dir() -> Path:
    """获取脚本所在目录（支持直接运行和被 Claude Code 导入）"""
    try:
        return Path(__file__).parent.resolve()
    except NameError:
        # 在 Claude Code 中运行时 __file__ 未定义，使用当前工作目录
        return Path.cwd().resolve()


def create_output_dir(input_text: str) -> Path:
    """创建 outputs/<时间戳>_<短标题>/ 目录"""
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    # 从输入中提取短标题（取前 20 个中文/英文字符，去掉特殊符号）
    short_title = re.sub(r'[^\w\u4e00-\u9fff]', '', input_text)[:20]
    if not short_title:
        short_title = "prd"
    dir_name = f"{timestamp}_{short_title}"
    script_dir = get_script_dir()
    output_dir = script_dir / "outputs" / dir_name
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_print(f"✓ 输出目录：{output_dir}", flush=True)
    return output_dir


def export_prd(output_dir: Path, filename: str, content: str):
    """导出 PRD 版本到输出目录"""
    filepath = output_dir / filename
    filepath.write_text(content, encoding="utf-8")
    safe_print(f"  📄 已导出：{filepath}", flush=True)


def export_review_log(output_dir: Path, reviews: list):
    """导出所有评审记录到 review_log.md"""
    filepath = output_dir / "review_log.md"
    with open(filepath, "w", encoding="utf-8") as f:
        f.write("# 评审记录\n\n")
        for title, content in reviews:
            timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            f.write(f"---\n\n## {title}\n*{timestamp}*\n\n{content}\n\n")
    safe_print(f"  📄 已导出：{filepath}", flush=True)


# ── 追问澄清 ─────────────────────────────────────────────────────────────────

def clarify_input(input_text: str, mode: str, preset_answers: list = None) -> str:
    """在生成或评审前追问用户，澄清需求边界和项目背景。返回澄清后的完整上下文。

    preset_answers: 预设回答列表，按顺序对应问题。
                    传入时跳过 input()，直接构建上下文（Claude Code 专用）。
                    None 时走交互模式（终端直接运行用）。
    """
    if mode == "idea":
        user_msg = f"用户给了一句话想法，请追问澄清：\n\n{input_text}"
    else:
        user_msg = f"用户提供了一份完整 PRD，请追问项目背景以便后续评审更有针对性：\n\n{input_text[:3000]}"

    safe_print(f"\n{'─'*50}")
    safe_print(f"▶ 追问澄清：分析输入，生成关键问题...", flush=True)

    clarification = call_agent(
        CLARIFIER_PROMPT,
        user_msg,
        "⓪ 追问澄清 Agent",
        model=AGENT_MODELS["clarifier"],
    )

    # 解析追问结果
    try:
        parsed = json.loads(clarification)
    except json.JSONDecodeError:
        match = re.search(r'\{.*\}', clarification, re.DOTALL)
        parsed = json.loads(match.group()) if match else None

    if parsed and "questions" in parsed:
        safe_print(f"\n📋 需求理解：{parsed.get('understanding', '（无）')}", flush=True)

        # 判断是否在真实终端中运行（非 Claude Code 环境）
        is_interactive = sys.stdin.isatty() and preset_answers is None

        if is_interactive:
            safe_print(f"\n❓ 请回答以下澄清问题（直接输入答案，输入空行结束）：\n", flush=True)
        else:
            safe_print(f"\n📎 非交互模式：使用预设回答（共 {len(preset_answers) if preset_answers else 0} 条）\n", flush=True)

        answers = []
        for i, q in enumerate(parsed["questions"], 1):
            safe_print(f"  Q{i}: {q['question']}", flush=True)
            if q.get("options"):
                safe_print(f"      参考选项：{' / '.join(q['options'])}", flush=True)
            safe_print(f"      （原因：{q.get('why', '')}）", flush=True)

            if is_interactive:
                # 终端直接运行：交互式输入
                answer = input(f"  A{i}: ").strip()
            elif preset_answers and i - 1 < len(preset_answers):
                # Claude Code 模式：使用预设答案
                answer = str(preset_answers[i - 1]).strip()
                safe_print(f"  A{i}: {answer}（预设）", flush=True)
            else:
                # Claude Code 模式：没有预设答案，让 AI 自行判断
                answer = "（未提供，请根据上下文和常识自行判断）"
                safe_print(f"  A{i}: {answer}", flush=True)

            if answer:
                answers.append(f"Q: {q['question']}\nA: {answer}")
            safe_print("", flush=True)

        if answers:
            context = f"原始输入：\n{input_text}\n\n澄清问答：\n" + "\n\n".join(answers)
            return context

    return input_text


# ── main pipeline ─────────────────────────────────────────────────────────────

def run_pipeline(input_text: str, mode: str, skip_generate: bool = False, save_files: bool = True, preset_answers: list = None) -> dict:
    """
    skip_generate=False: 模式一，从想法生成 PRD 再评审
    skip_generate=True:  模式二，输入就是 PRD，直接评审
    save_files=True:     是否保存文件到 outputs/ 目录（Claude Code 中设为 True）
    preset_answers:      预设澄清回答列表，Claude Code 模式下传入跳过 input()

    返回包含所有结果的字典，方便 Claude Code 处理
    """
    # 创建输出目录，日志文件放在项目目录内
    output_dir = create_output_dir(input_text)
    log_file = output_dir / "pm-progress.md"
    global LOG_FILE
    LOG_FILE = log_file
    init_log(log_file, input_text, mode)

    reviews = []  # 收集所有评审记录

    # ⓪ 追问澄清（两种模式都有）
    clarify_mode = "prd" if skip_generate else "idea"
    clarified_context = clarify_input(input_text, clarify_mode, preset_answers)
    append_log(log_file, "⓪ 追问澄清", clarified_context)

    if skip_generate:
        # 模式二：输入就是 PRD，直接进入评审
        final_prd = input_text
        prd_version = 0
    else:
        # 模式一：① 生成初版 PRD
        prd = call_agent(
            GENERATOR_PROMPT,
            f"请根据以下内容生成完整 PRD：\n\n{clarified_context}",
            "① Generator — 初版 PRD",
            model=AGENT_MODELS["generator"],
        )
        append_log(log_file, "① Generator — 初版 PRD (v1)", prd)
        export_prd(output_dir, "prd_v1.md", prd)
        prd_version = 1
        final_prd = prd

    rewrite_round = 0
    user_score = 0
    eng_risk_count = 99

    # ── Orchestrator 驱动的主循环 ──────────────────────────────────────────────
    while True:

        # ② + ④ 用户 + 工程师并行评审
        safe_print(f"\n{'─'*50}")
        safe_print(f"▶ 用户 + 工程师并行评审（第 {rewrite_round + 1} 轮）...")

        # 把澄清上下文也传给评审 agent，让他们了解项目背景
        review_context = f"项目背景（追问澄清结果）：\n{clarified_context}\n\n---\n\n请评审以下 PRD：\n\n{final_prd}"

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            user_future = executor.submit(
                call_agent,
                USER_AGENT_PROMPT,
                review_context,
                f"② 用户视角 Agent（第 {rewrite_round + 1} 轮）",
                AGENT_MODELS["user"],
            )
            eng_future = executor.submit(
                call_agent,
                ENGINEER_PROMPT,
                review_context,
                f"④ 工程师 Agent（第 {rewrite_round + 1} 轮）",
                AGENT_MODELS["engineer"],
            )
            user_review = user_future.result()
            eng_review = eng_future.result()

        # 记录评审结果
        append_log(log_file, f"② 用户视角评审（第 {rewrite_round + 1} 轮）", user_review)
        append_log(log_file, f"④ 工程师评审（第 {rewrite_round + 1} 轮）", eng_review)
        reviews.append((f"用户视角评审（第 {rewrite_round + 1} 轮）", user_review))
        reviews.append((f"工程师评审（第 {rewrite_round + 1} 轮）", eng_review))

        user_score = extract_score(user_review, r'评分[：:]\s*(\d+)/10')
        eng_risk_count = extract_high_risk_count(eng_review)

        safe_print(f"\n📊 并行评审结果：用户评分 {user_score}/10，工程高风险 {eng_risk_count} 条", flush=True)

        # Orchestrator 统一判断两个评审结果
        decision = call_orchestrator(read_log(log_file))

        if decision["action"] == "rewrite" and rewrite_round < MAX_REWRITE_ROUNDS:
            rewrite_round += 1
            prd_version += 1
            safe_print(f"\n⟳ 触发第 {rewrite_round} 次重写（用户: {user_score}/10, 工程风险: {eng_risk_count} 条）", flush=True)
            final_prd = call_agent(
                GENERATOR_PROMPT,
                f"原版 PRD：\n\n{final_prd}\n\n"
                f"用户反馈：\n\n{user_review}\n\n"
                f"工程师反馈：\n\n{eng_review}\n\n"
                f"请根据以上反馈修订 PRD。",
                f"③ Generator — 第 {rewrite_round} 次重写",
                model=AGENT_MODELS["generator"],
            )
            append_log(log_file, f"③ Generator — 重写 v{prd_version}", final_prd)
            export_prd(output_dir, f"prd_v{prd_version}.md", final_prd)
            continue

        # 评审通过，进入业务顾问环节
        break

    # ⑤ 业务顾问建议（不做决策，提供联动建议）
    advisor_review = call_agent(
        BUSINESS_ADVISOR_PROMPT,
        f"项目背景（追问澄清结果）：\n{clarified_context}\n\n"
        f"PRD：\n\n{final_prd}\n\n"
        f"用户评审（{user_score}/10）：\n\n{user_review}\n\n"
        f"工程评审（高风险 {eng_risk_count} 条）：\n\n{eng_review}",
        "⑤ 业务顾问 Agent",
        model=AGENT_MODELS["business_advisor"],
    )
    append_log(log_file, "⑤ 业务顾问建议", advisor_review)
    reviews.append(("业务顾问建议", advisor_review))

    # 导出最终文件
    if prd_version > 0:
        export_prd(output_dir, "FINAL_PRD.md", final_prd)
    export_review_log(output_dir, reviews)

    # 汇总输出
    safe_print(f"\n{'═'*50}", flush=True)
    safe_print(f"✅ 评审流程完成！", flush=True)
    safe_print(f"   重写轮次: {rewrite_round} 轮", flush=True)
    safe_print(f"   用户最终评分: {user_score}/10", flush=True)
    safe_print(f"   工程高风险: {eng_risk_count} 条", flush=True)
    safe_print(f"   完整日志: {log_file}", flush=True)
    safe_print(f"   📁 输出目录: {output_dir.resolve()}", flush=True)
    safe_print(f"{'═'*50}", flush=True)
    safe_print(f"\n⏳ 最终决策权交给你。请查看以上评审结果和业务顾问建议后做出判断。", flush=True)

    # 打印最终 PRD 摘要（前 500 字）
    safe_print(f"\n📋 PRD 摘要（前 500 字）：", flush=True)
    safe_print(f"{'─'*50}", flush=True)
    safe_print(final_prd[:500], flush=True)
    if len(final_prd) > 500:
        safe_print(f"\n... （完整版见 {output_dir}）", flush=True)

    # 返回结果字典供 Claude Code 使用
    return {
        "output_dir": output_dir,
        "log_file": log_file,
        "final_prd": final_prd,
        "prd_version": prd_version,
        "reviews": reviews,
        "user_score": user_score,
        "eng_risk_count": eng_risk_count,
        "rewrite_round": rewrite_round
    }


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="PM Harness")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--idea", type=str, help="模式一：一句话想法 → 生成 PRD → 评审")
    group.add_argument("--prd",  type=str, help="模式二：已有 PRD → 直接评审")
    parser.add_argument(
        "--answers",
        type=str,
        default=None,
        help='预设澄清回答（JSON 数组），按问题顺序传入。'
             '例：\'["内部员工工具", "B端销售团队", "接入现有OA系统"]\''
             '（Claude Code 模式下使用，跳过交互式 input()）'
    )
    args = parser.parse_args()

    # 解析预设答案
    preset_answers = None
    if args.answers:
        try:
            preset_answers = json.loads(args.answers)
            if not isinstance(preset_answers, list):
                raise ValueError("--answers 必须是 JSON 数组格式")
        except (json.JSONDecodeError, ValueError) as e:
            safe_print(f"❌ --answers 解析失败: {e}", file=sys.stderr, flush=True)
            safe_print(f"   正确格式示例：'[\"答案1\", \"答案2\", \"答案3\"]'", file=sys.stderr, flush=True)
            sys.exit(1)

    if args.idea:
        run_pipeline(args.idea, "模式一（想法）", skip_generate=False, preset_answers=preset_answers)
    else:
        prd_path = Path(args.prd)
        if not prd_path.exists():
            safe_print(f"❌ 文件不存在: {prd_path}", file=sys.stderr, flush=True)
            sys.exit(1)
        run_pipeline(prd_path.read_text(encoding="utf-8"), "模式二（PRD）", skip_generate=True, preset_answers=preset_answers)


if __name__ == "__main__":
    main()