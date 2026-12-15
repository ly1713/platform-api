/**
 * Run with: node_modules/.bin/esbuild src/utils/callLog.test.ts --bundle --platform=node \
 *           --format=esm --outfile=/tmp/callLog.test.mjs && node /tmp/callLog.test.mjs
 *
 * 下面的参数串都按 app/api/skills.py、agent_breakdown.py 等处写日志时的 f-string
 * 原样构造（含 Python `None`、裸平台名、平台:关键词、列表 repr 等形态）。
 */
import {
  actionLabel,
  formatDuration,
  humanizeParams,
  keyLabel,
  statusClass,
  statusLabel,
  statusNote,
} from './callLog'

function eq(actual: unknown, expected: unknown, label: string) {
  const a = JSON.stringify(actual)
  const b = JSON.stringify(expected)
  if (a !== b) throw new Error(`${label}: got ${a}, expected ${b}`)
}

// ---- 空 / 没参数 ----
eq(humanizeParams(''), '', '空串')
eq(humanizeParams(null), '', 'null')
eq(humanizeParams('   '), '', '空白')
eq(humanizeParams('invalid'), '参数无效', '参数无效')

// ---- 搜索素材：platform / kw / cat / sort，缺失值写成了 None ----
eq(
  humanizeParams('platform=douyin kw=露营 cat=None sort=latest'),
  '平台：抖音 · 关键词：露营 · 排序：最新入库',
  'search_assets 常见形态',
)
eq(
  humanizeParams('platform=None kw=None cat=None sort=published_at'),
  '排序：发布时间',
  '只有默认排序时剩下的不为空',
)
eq(
  humanizeParams('platform=bilibili kw=露营 装备 cat=户外 sort=like_count'),
  '平台：B站 · 关键词：露营 装备 · 分类：户外 · 排序：点赞数',
  '关键词带空格不被切开',
)
eq(humanizeParams('platform=xhs kw=None cat=None sort=synced_at'), '平台：小红书 · 排序：同步时间', 'xhs slug')

// ---- 裸平台名 / 平台:关键词 / 链接 / 会话 ----
eq(humanizeParams('douyin'), '平台：抖音', '扫码登录只记了平台名')
eq(humanizeParams('wechat_mp'), '平台：微信公众号', '公众号 slug')
eq(humanizeParams('douyin:露营装备'), '平台：抖音 · 关键词：露营装备', '创建采集任务')
eq(
  humanizeParams('bilibili:露营装备 n=12'),
  '平台：B站 · 关键词：露营装备 · 数量：12',
  '试搜平台带结果数',
)
eq(
  humanizeParams('https://mp.weixin.qq.com/s?__biz=abc&mid=1234567890'),
  '链接：mp.weixin.qq.com/s?__biz=abc&mid=1234567890',
  '导入文章只记了链接',
)
eq(
  humanizeParams('0f8fad5b-d9cb-469f-a165-70867728950e'),
  '会话：0f8fad5b',
  '扫码轮询只记了 session_id',
)

// ---- 编号类参数 ----
eq(humanizeParams('asset=12'), '素材 #12', '查看素材')
eq(humanizeParams('asset=12 action=download'), '素材 #12 · 动作：下载', '触发下载')
eq(humanizeParams('asset=12 action=understand'), '素材 #12 · 动作：视频理解', '触发视频理解')
eq(humanizeParams('asset=12 action=breakdown'), '素材 #12 · 动作：爆款拆解', '触发拆解')
eq(humanizeParams('asset=4 agent=claude-code'), '素材 #4 · 执行方：claude-code', '认领拆解')
eq(humanizeParams('asset_id=7 job=31'), '素材 #7 · 任务 #31', '删除素材')
eq(humanizeParams('id=3'), '账号 #3', '检查账号')
eq(humanizeParams('account=3'), '账号 #3', '刷新关注博主')
eq(humanizeParams('fc=9'), '关注博主 #9', '切换博主同步开关')
eq(humanizeParams('sub=5'), '订阅源 #5', '触发订阅同步')
eq(humanizeParams('task=8'), '采集任务 #8', '运行采集任务')
eq(humanizeParams('task=8 n=40'), '采集任务 #8 · 数量：40', '查看已采集内容')
eq(humanizeParams('job=21'), '任务 #21', '查看/重试任务')
eq(humanizeParams('content=99'), '内容 #99', '查看内容趋势')
eq(humanizeParams('author=12345'), '博主 #12345', '博主报告（数字 mid）')
eq(humanizeParams('author=UCabc_xyz'), '博主：UCabc_xyz', '博主报告（字符串 mid）')
eq(humanizeParams('q=怎么拍露营视频 n=5'), '搜索词：怎么拍露营视频 · 数量：5', '按意思搜素材')
eq(humanizeParams('n=3 fmt=markdown'), '数量：3 · 格式：Markdown', '导出素材')
eq(humanizeParams('n=3 fmt=json'), '数量：3 · 格式：JSON', '导出 JSON')
eq(humanizeParams('limit=20'), '条数：20', '待拆解列表')

// ---- 开关 / 筛选 / 列表 ----
eq(
  humanizeParams('account=3 key=favorite enabled=True'),
  '账号 #3 · 开关：收藏夹 · 启用：开',
  '打开收藏夹同步',
)
eq(
  humanizeParams('account=3 key=account enabled=False'),
  '账号 #3 · 开关：总开关 · 启用：关',
  '关闭总开关',
)
eq(
  humanizeParams('platform=douyin type=favorite'),
  '平台：抖音 · 类型：收藏夹',
  '订阅源筛选',
)
eq(
  humanizeParams('status=pending type=download'),
  '状态：等待中 · 类型：下载',
  '任务队列筛选',
)
eq(
  humanizeParams('status=None type=None'),
  '',
  '两个筛选都没填时不显示一行废话',
)
eq(
  humanizeParams("task=8 keys=['limit', 'enabled']"),
  '采集任务 #8 · 修改项：条数、启用',
  '修改采集任务（Python 列表 repr）',
)
eq(
  humanizeParams('task=8 keys=[]'),
  '采集任务 #8 · 修改项：无',
  '空修改列表',
)

// ---- 认不出的键原样保留，不吞信息 ----
eq(humanizeParams('foo=bar asset=1'), 'foo=bar · 素材 #1', '未知键不丢')
eq(humanizeParams('随便一段话'), '随便一段话', '未知裸串不丢')

// ---- 谁在调 ----
eq(keyLabel({ key_id: 3, key_name: '我的内容助手' }), '我的内容助手', 'Key 有名字')
eq(keyLabel({ key_id: 3, key_name: null }), '已删除的 Key #3', 'Key 行已不在')
eq(keyLabel({ key_id: null, key_name: null }), '管理员网页会话', '网页会话')
eq(keyLabel({ key_id: undefined, key_name: undefined }), '管理员网页会话', '字段缺省')

// ---- 做了什么 ----
eq(actionLabel({ tool: 'list_accounts', action: '查看账号列表' }), '查看账号列表', '后端给了中文名')
eq(actionLabel({ tool: 'future_tool', action: '' }), 'future_tool', '旧数据没中文名时退回原名')

// ---- 结果 ----
eq(statusLabel('ok'), '成功', 'ok')
eq(statusLabel('error'), '失败', 'error')
eq(statusLabel('denied'), '被拒绝', 'denied')
eq(statusLabel('weird'), 'weird', '未知状态原样')
eq(statusClass('ok'), 'ok', 'ok cls')
eq(statusClass('error'), 'bad', 'error cls')
eq(statusClass('denied'), 'warn', 'denied cls')
eq(statusClass('weird'), 'warn', '未知 cls')
eq(statusNote('ok'), '', '成功无注释')
eq(statusNote('denied').startsWith('被拒绝：'), true, 'denied 有解释')
eq(statusNote('error').startsWith('失败：'), true, 'error 有解释')

// ---- 耗时 ----
eq(formatDuration(0), '不到 1 毫秒', '0ms')
eq(formatDuration(13), '13 毫秒', '13ms')
eq(formatDuration(999), '999 毫秒', '999ms')
eq(formatDuration(1000), '1.0 秒', '1s')
eq(formatDuration(1500), '1.5 秒', '1.5s')
eq(formatDuration(12345), '12 秒', '12s')
eq(formatDuration(65000), '1 分 5 秒', '1m5s')
eq(formatDuration(120000), '2 分钟', '2m')
eq(formatDuration(null), '—', 'null')
eq(formatDuration(undefined), '—', 'undefined')

console.log('callLog OK (60 cases)')
