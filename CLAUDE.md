# PM Harness — CLAUDE.md

这是一个 5-agent PRD 评审 harness，帮助 PM 在提案阶段发现问题。
不是固定顺序的 workflow——Orchestrator 读取共享上下文后自主决定下一步。
最终决策权始终在用户手上，agent 只提供评审和建议。

---

## 项目结构

```
pm-harness/
├── harness.py          # 主脚本，Orchestrator + 5 agent 循环
├── CLAUDE.md           # 本文件
└── outputs/            # 每次运行自动创建子目录
    └── <时间戳>_<标题>/
        ├── pm-progress.md   # 本次运行的完整决策日志
        ├── prd_v1.md        # 初版 PRD
        ├── prd_v2.md        # 重写版（如有）
        ├── FINAL_PRD.md     # 通过评审的版本
        └── review_log.md    # 所有评审记录
```

---

## 安装 Skills

```bash
# 1. 添加 marketplace
/plugin marketplace add alirezarezvani/claude-skills

# 2. 全部安装
/plugin install product-skills@claude-code-skills        # Generator + 产品负责人
/plugin install c-level-skills@claude-code-skills        # 产品负责人（ceo-advisor / cto-advisor）
/plugin install engineering-advanced-skills@claude-code-skills  # 工程师

# 或者手动复制指定 skill（推荐，更精准）
cp -r product-team/product-manager-toolkit ~/.claude/skills/
cp -r product-team/agile-product-owner ~/.claude/skills/
cp -r product-team/ux-researcher-designer ~/.claude/skills/
cp -r product-team/competitive-teardown ~/.claude/skills/
cp -r product-team/product-strategist ~/.claude/skills/
cp -r c-level-advisor/cto-advisor ~/.claude/skills/
cp -r c-level-advisor/ceo-advisor ~/.claude/skills/
cp -r engineering/api-design-reviewer ~/.claude/skills/
```

---

## 5 个 Agent 的职责

| # | Agent | 职责 | 内嵌方法论 |
|---|---|---|---|
| ⓪ | 追问澄清 | 生成/评审前追问用户，明确需求边界和项目背景 | 需求本质、目标用户、业务线、上下游依赖 |
| ① | Generator | 生成初版 PRD（仅模式一） | RICE 框架、INVEST 用户故事、验收条件 |
| ② | 用户 | 挑剔真实使用场景，打分 0-10 | 用户画像、旅程地图、Nielsen 启发式、竞品分析 |
| ④ | 工程师 | 技术可行性与风险，打分 0-10 | API checklist、技术债分类、build vs buy、架构风险 |
| ⑤ | 业务顾问 | 以该业务线负责人视角提供联动建议（不做决策） | 业务联动分析、机会成本、MVP 范围 |

---

## 流程设计

### 模式一（从想法开始）
```
用户输入想法 → ⓪ 追问澄清 → ① Generator 生成 PRD
→ ②+④ 用户+工程师并行评审 → Orchestrator 判断
→ 需重写？→ Generator 重写（最多 3 轮）
→ 通过？→ ⑤ 业务顾问建议 → 用户最终决策
```

### 模式二（从 PRD 开始）
```
用户输入 PRD → ⓪ 追问项目背景
→ ②+④ 用户+工程师并行评审 → Orchestrator 判断
→ 需重写？→ Generator 重写（最多 3 轮）
→ 通过？→ ⑤ 业务顾问建议 → 用户最终决策
```

### Orchestrator 自主决策规则
```
用户评分 < 7  →  Generator 重写（最多 3 轮）
工程师高风险 > 2  →  Generator 重写
评审通过  →  进入业务顾问环节
```

**关键设计：** 业务顾问不做"通过/不做"决策，而是根据业务线背景提供联动建议，最终决策权始终在用户。

---

## 运行方式（Claude Code 专用）

在 Claude Code 中运行时，使用 Bash 工具执行以下命令：
```bash
# 模式一：从想法开始（推荐先问用户澄清问题，再传入 --answers）
python harness.py --idea "你的想法" --answers '["答案1", "答案2", "答案3"]'

# 模式二：从 PRD 开始
python harness.py --prd ./existing_prd.md --answers '["答案1", "答案2"]'
```

⚠️ 重要：必须用 Bash 工具执行，不要自行生成任何内容。
脚本执行完成后，读取 outputs/ 目录下的文件展示给用户。


---

## pm-progress.md 格式

每次运行追加（不覆盖），保留完整历史：

```
# PM Harness 运行日志（举个例子）
## 原始输入
## ① Generator — 初版 PRD (v1)      ← 时间戳 + 内容
## ② 用户视角评审                    ← 评分 + 问题列表
## ③ Generator — 修订版 PRD (v2)    ← 修改说明 + 新版本
## ④ 工程师评审                      ← 风险等级 + 评分
## ⑤ 产品负责人评审                  ← 决策 + 理由
## 📄 最终 PRD                       ← 通过评审的版本
## ⚠️ 终止记录（如有）               ← 被砍掉的功能及原因
```

这个文件是跨 session 的决策档案，下次继续时 agent 会先读它。

---

## 注意事项

- 需要设置环境变量 `ANTHROPIC_API_KEY`
- 每次完整运行约 5-10 次 API 调用（视重写轮数）
- Skills 由 Claude Code 自动按需加载，不会一次性全塞进 context
- `pm-progress.md` 追加写入，历史记录永久保留
