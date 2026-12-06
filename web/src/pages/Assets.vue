<template>
  <div class="ui-page">
    <div class="ui-head">
      <h1>素材库</h1>
      <span class="sub">共 {{ total }} 条 · 视频可播放，文章可阅读</span>
      <div class="grow" />
      <button class="ui-btn" @click="load">刷新</button>
      <button class="ui-btn" @click="importDialog = true">导入文章</button>
      <button class="ui-btn primary" :disabled="!selected.length" @click="exportSel('md')">
        导出 Markdown
      </button>
      <button class="ui-btn" :disabled="!selected.length" @click="exportSel('json')">导出 JSON</button>
    </div>

    <!-- 筛选条：类型 / 平台 / 分类 / 状态 -->
    <div class="ui-filters">
      <div class="ui-seg">
        <button v-for="v in typeTabs" :key="v.k" :class="{ on: filters.content_type === v.k }" @click="setType(v.k)">
          {{ v.label }}
        </button>
      </div>
      <el-select v-model="filters.content_type" placeholder="内容类型" clearable size="small" style="width: 120px" @change="reloadFromFirstPage">
        <el-option v-for="t in contentTypes" :key="t.value" :label="t.label" :value="t.value" />
      </el-select>
      <el-select v-model="filters.platform" placeholder="平台" clearable size="small" style="width: 130px" @change="reloadFromFirstPage">
        <el-option label="B站" value="bilibili" />
        <el-option label="抖音" value="douyin" />
        <el-option label="快手" value="kuaishou" />
        <el-option label="知乎" value="zhihu" />
        <el-option label="小红书" value="xhs" />
        <el-option label="微信公众号" value="wechat_mp" />
      </el-select>
      <el-select v-model="filters.account_id" placeholder="账号" clearable size="small" style="width: 170px" @change="reloadFromFirstPage">
        <el-option
          v-for="a in filteredAccounts"
          :key="a.id"
          :label="a.display_name || `${a.platform} #${a.id}`"
          :value="a.id"
        />
      </el-select>
      <el-select v-model="filters.category" placeholder="分类" clearable size="small" style="width: 150px" @change="reloadFromFirstPage">
        <el-option v-for="(label, key) in taxonomy" :key="key" :label="label" :value="key" />
      </el-select>
      <el-select v-model="filters.transcribe_status" placeholder="转录状态" clearable size="small" style="width: 130px" @change="reloadFromFirstPage">
        <el-option label="待转录" value="pending" />
        <el-option label="已完成" value="done" />
        <el-option label="失败" value="error" />
      </el-select>
      <!-- 排序：全部倒序，默认「按发布时间」（作品发布先后，不是入库先后） -->
      <el-select v-model="filters.sort" size="small" style="width: 150px" @change="reloadFromFirstPage">
        <el-option label="按发布时间（默认）" value="published_at" />
        <el-option label="按入库时间" value="latest" />
        <el-option label="按同步时间" value="synced_at" />
        <el-option label="按点赞数" value="like_count" />
      </el-select>
      <span class="grow" />
      <span v-if="selected.length" class="ui-badge acc">已选 {{ selected.length }} 条</span>
    </div>

    <!-- 卡片网格 -->
    <div v-loading="loading">
      <div v-if="!loading && !assets.length" class="ui-empty">
        <div class="big">还没有素材</div>
        <p>去「关键词采集」或「关注列表」跑一次同步，素材会自动入库。</p>
      </div>
      <div v-else class="asset-grid">
        <article v-for="a in assets" :key="a.asset_id" class="asset" :class="{ picked: isPicked(a) }">
          <!-- 上：封面（可点即开始：视频播放 / 文章阅读） -->
          <div
            class="cover"
            :class="{ clickable: canOpen(a) }"
            :role="canOpen(a) ? 'button' : undefined"
            :title="coverHint(a)"
            @click="onCoverClick(a)"
          >
            <!-- 封面走服务端代理：抖音/B站封面是签名防盗链地址，直连会过期或 403。
                 加载失败时自动退回占位符，避免留下空白/破图。 -->
            <img v-if="a.has_cover && a.cover_allowed !== false && !coverFailed(a.asset_id)"
              :src="coverSrc(a.asset_id)" alt=""
              loading="lazy" @error="markCoverFailed(a.asset_id)" />
            <span v-else class="ph">
              <span class="ph-ic" aria-hidden="true">{{ a.content_type === 'video' ? '▶' : '¶' }}</span>
              <span class="ph-t">{{ typeLabel(a.content_type) }}</span>
            </span>
            <!-- 平台标：纯图标，无黑底 -->
            <span class="badge-plat"><PlatformMark :platform="a.platform" :show-label="false" size="sm" plain /></span>
            <span v-if="a.duration_sec" class="badge-dur">{{ mmss(a.duration_sec) }}</span>
            <span v-if="canOpen(a)" class="cover-cta">
              <span class="cta-ic">{{ a.content_type === 'video' ? '▶' : '阅' }}</span>
            </span>
            <span v-else-if="a.content_type === 'video'" class="badge-nofile">未下载</span>
          </div>

          <!-- 下：信息（正文用 flex:1 撑满，操作区贴底） -->
          <div class="body">
            <div class="title-row">
              <span class="type-tag">{{ typeLabel(a.content_type) }}</span>
              <div class="title" :title="a.title">{{ a.title || '（无标题）' }}</div>
            </div>

            <div class="author">
              <span class="ava" :style="authorAvatarUrl(a) ? { backgroundImage: `url(${authorAvatarUrl(a)})` } : {}">
                {{ authorAvatarUrl(a) ? '' : (a.author_name || '?').slice(0, 1) }}
              </span>
              <a v-if="safeExternalUrl(a.author_home_url)" :href="safeExternalUrl(a.author_home_url)" target="_blank" rel="noopener noreferrer" class="aname">
                {{ a.author_name || a.author_id }}
              </a>
              <span v-else class="aname">{{ a.author_name || '未知博主' }}</span>
              <span v-if="a.auto_category" class="ui-badge acc cat-inline">
                {{ taxonomy[a.auto_category] || a.auto_category }}
              </span>
              <span v-else class="ui-badge none cat-inline">未判类</span>
            </div>

            <!-- 元数据：左右两列，压缩卡片高度 -->
            <div class="meta-grid">
              <div class="mrow"><span class="mk">发布</span><span class="mv">{{ fmtDate(a.published_at) }}</span></div>
              <div class="mrow"><span class="mk">同步</span><span class="mv">{{ fmtMinute(a.synced_at || a.created_at) }}</span></div>
              <div class="mrow" v-if="playUnknown(a)">
                <span class="mk">播放</span>
                <span class="mv metric-unknown">
                  未抓到
                  <button class="ui-link-btn" title="从平台重新拉取播放与互动指标" @click="refreshMetrics(a.asset_id)">
                    补抓
                  </button>
                </span>
              </div>
              <div class="mrow" v-if="hasEngagement(a)">
                <span class="mk">互动</span>
                <span class="mv nums-inline">
              <span v-if="hasMetric(a.metrics?.like)"><b>{{ compact(a.metrics.like) }}</b> 赞</span>
              <span v-if="hasMetric(a.metrics?.comment)"><b>{{ compact(a.metrics.comment) }}</b> 评</span>
              <span v-if="hasMetric(a.metrics?.favorite)"><b>{{ compact(a.metrics.favorite) }}</b> 藏</span>
                </span>
              </div>
              <div class="mrow"><span class="mk">大小</span><span class="mv">{{ bytes(a.size_bytes) }}</span></div>
            </div>

            <div class="foot">
              <span class="stagers">
                <span
                  class="ui-badge"
                  :class="statusTone(a.transcribe_status)"
                  :title="'转录：' + s(a.transcribe_status)"
                >转录 {{ s(a.transcribe_status) }}</span>
                <span
                  class="ui-badge"
                  :class="statusTone(a.analyze_status)"
                  :title="'分析速览：' + s(a.analyze_status)"
                >速览 {{ s(a.analyze_status) }}</span>
                <span
                  class="ui-badge"
                  :class="statusTone(a.download_status)"
                  :title="a.download_status === 'error' ? (a.error || '下载失败') : ''"
                >{{ s(a.download_status) }}</span>
              </span>
              <span class="grow" />
              <label v-if="selected.length || pickMode" class="pick">
                <input type="checkbox" :checked="isPicked(a)" @change="togglePick(a)" />
              </label>
            </div>

            <div class="acts">
              <button class="ui-btn sm" @click="openDetail(a.asset_id)">详情</button>
              <button
                v-if="a.download_status === 'error' || a.download_status === 'pending'"
                class="ui-btn sm"
                @click="act(a.asset_id, 'download')"
              >
                {{ a.download_status === 'error' ? '重新下载' : '开始下载' }}
              </button>
              <button
                class="ui-btn sm"
                :disabled="a.download_status !== 'done'"
                @click="act(a.asset_id, 'transcribe')"
              >
                {{ isTranscribed(a) ? '重新转录' : '转录' }}
              </button>
              <button
                class="ui-btn sm"
                :disabled="a.download_status !== 'done'"
                title="生成速览：一段摘要 + 标签，快速了解内容"
                @click="act(a.asset_id, 'analyze')"
              >
                {{ isAnalyzed(a) ? '重新速览' : '速览' }}
              </button>
              <button class="ui-btn sm" @click="refreshMetrics(a.asset_id)">刷新指标</button>
            </div>
          </div>
        </article>
      </div>
    </div>

    <!-- 总数来自 X-Total-Count，不只是当前页长度。 -->
    <PagedBar :page="page" :page-size="pageSize" :total="total" :disabled="loading" @change="goPage" />

    <!-- 视频播放器（走 Range 流式接口，可拖进度条） -->
    <div v-if="player" class="ui-modal" @click.self="player = null">
      <div class="ui-modal-box wide player-box">
        <div class="ui-panel-head">
          <h2>{{ player.title || '（无标题）' }}</h2>
          <div class="grow" />
          <button class="ui-btn ghost sm" @click="player = null">关闭</button>
        </div>
        <div class="player-wrap">
          <video
            :src="mediaSrc(player.asset_id)"
            controls
            autoplay
            playsinline
            preload="metadata"
          />
        </div>
        <div class="player-meta">
          <PlatformMark :platform="player.platform" size="sm" />
          <span>· {{ player.author_name || '未知博主' }}</span>
          <span>{{ fmtDate(player.published_at) }} 发布 · {{ bytes(player.size_bytes) }}</span>
        </div>
      </div>
    </div>

    <!-- 文章阅读视图 -->
    <div v-if="article" class="ui-modal article-modal" @click.self="article = null">
      <div class="ui-modal-box wide">
        <div class="ui-panel-head">
          <h2>{{ article.title }}</h2>
          <div class="grow" />
          <a v-if="safeExternalUrl(article.url)" class="ui-btn sm" :href="safeExternalUrl(article.url)" target="_blank" rel="noopener noreferrer">打开原文</a>
          <button class="ui-btn ghost sm" @click="article = null">关闭</button>
        </div>
        <div class="ui-modal-body article-body">
          <p class="art-meta">{{ article.author_name }} · {{ fmtDate(article.published_at) }}</p>
          <SafeHtml v-if="article.html" :html="article.html" class="art-html" />
          <pre v-else class="art-text">{{ article.text }}</pre>
        </div>
      </div>
    </div>

    <el-dialog v-model="importDialog" title="导入微信公众号文章" width="520px">
      <el-input v-model="importUrl" placeholder="https://mp.weixin.qq.com/s/..." clearable />
      <p class="hint">仅支持单篇文章链接。批量历史文章列表接口微信已关闭，无法导入整号历史。</p>
      <template #footer>
        <el-button @click="importDialog = false">取消</el-button>
        <el-button type="primary" :loading="importing" @click="doImport">导入</el-button>
      </template>
    </el-dialog>

    <el-drawer
      v-model="drawer"
      title="素材详情"
      size="min(860px, 92vw)"
      append-to-body
      @close="closeDrawer"
    >
      <div v-if="detail" class="dt">
        <!-- 头部：标题 + 来源 -->
        <header class="dt-head">
          <h3 class="dt-title">{{ detail.content?.title }}</h3>
          <p class="dt-sub">
            <PlatformMark :platform="detail.content?.platform" size="sm" />
            <span>{{ detail.content?.author_name }}</span>
            <span v-if="fmtDate(detail.content?.published_at)">· {{ fmtDate(detail.content?.published_at) }} 发布</span>
          </p>
        </header>

        <!-- 分档加工：置顶（最常做的操作放最上面） -->
        <section class="dt-block dt-pin">
          <div class="tier-row">
            <span class="dt-block-title">分档加工</span>
            <el-tag size="small" type="info">当前档位：{{ tierLabel(detail.status?.tier) }}</el-tag>
            <el-tag size="small" :type="t(proc.understand_status)">理解 {{ sStatus(proc.understand_status) }}</el-tag>
          </div>
          <div v-if="pipelineSteps.length" class="wf-steps">
            <div v-for="step in pipelineSteps" :key="step.step" class="wf-step" :class="stepTone(step.status)">
              <span class="wf-dot" aria-hidden="true" />
              <span class="wf-name">{{ stepLabel(step.step) }}</span>
              <span class="wf-state">{{ stepStateText(step.status) }}</span>
              <span v-if="step.status === 'waiting_prerequisite' && step.blocked_by?.length" class="wf-blocked">
                等待 {{ step.blocked_by.map(stepLabel).join('、') }}
              </span>
              <template v-else-if="step.status === 'skipped' && step.skip_reason">
                <span class="wf-blocked">{{ skipReasonText(step.skip_reason) }}</span>
                <a
                  v-if="skipNeedsSetup(step.skip_reason)"
                  class="wf-fix"
                  href="#/models"
                  @click.prevent="goModels"
                >去配置模型</a>
              </template>
              <span v-else-if="step.status === 'external'" class="wf-blocked">
                料包已备好，等外部 Agent 认领
              </span>
            </div>
          </div>
          <div class="tier-actions">
            <el-button size="small" :loading="procBusy" :disabled="procBusy" @click="runProcess('basic')">转录（普通）</el-button>
            <el-button size="small" type="primary" :loading="procBusy" :disabled="procBusy" @click="runProcess('advanced')">视频理解（高级）</el-button>
            <el-checkbox v-model="proc.use_cover">判类用封面</el-checkbox>
            <el-select v-model="proc.force_category" placeholder="改类型重跑（可选）" clearable size="small" style="width: 180px">
              <el-option v-for="(label, key) in taxonomy" :key="key" :label="label" :value="key" />
            </el-select>
            <el-button size="small" :loading="procBusy" :disabled="!proc.force_category || procBusy" @click="runReclassify">按类型重跑</el-button>
          </div>
        </section>

        <!-- 横向 tab -->
        <nav class="dt-tabs" role="tablist">
          <button
            v-for="tb in detailTabs" :key="tb.k"
            class="dt-tab" :class="{ on: detailTab === tb.k }"
            role="tab" :aria-selected="detailTab === tb.k"
            @click="detailTab = tb.k"
          >
            {{ tb.label }}
            <span v-if="tb.count !== undefined && tb.count !== null" class="dt-tab-n">{{ tb.count }}</span>
          </button>
        </nav>

        <!-- Tab: 文件 / 链接 -->
        <section v-show="detailTab === 'files'" class="dt-pane">
          <div class="dt-field">
            <span class="dt-k">相对目录</span>
            <code class="dt-dir" :title="detail.file?.relative_path || ''">{{ detail.file?.relative_path || '—' }}</code>
          </div>
          <div class="dt-field">
            <span class="dt-k">视频文件</span>
            <span class="dt-v">{{ detail.file?.video_file || '—' }}</span>
          </div>
          <div class="dt-actions">
            <a
              v-if="safeExternalUrl(detail.content?.url)"
              class="ui-btn primary sm"
              :href="safeExternalUrl(detail.content?.url)" target="_blank" rel="noopener noreferrer"
            >打开原链接</a>
            <span v-else class="c-meta">该素材没有原始链接</span>
            <button class="ui-btn danger sm" @click="removeAsset">删除</button>
          </div>
        </section>

        <!-- Tab: 转录 -->
        <section v-show="detailTab === 'transcript'" class="dt-pane">
          <el-input v-if="detail.transcript" type="textarea" :rows="18" :model-value="detail.transcript.full_text" readonly />
          <el-empty v-else description="尚无转录" :image-size="60" />
        </section>

        <!-- Tab: 分析 -->
        <section v-show="detailTab === 'analysis'" class="dt-pane">
          <p class="dt-hint">
            <b>速览</b>：转录后可自动生成的轻量结果，只有摘要 + 标签，用于快速扫一眼、检索和导出。
            要看「为什么火 + 怎么复刻」的深度报告，请切到「爆款拆解」。
          </p>
          <div v-if="detail.analysis">
            <p><b>摘要：</b>{{ detail.analysis.summary }}</p>
            <div class="dt-tags">
              <el-tag v-for="tag in detail.analysis.tags" :key="tag" size="small">{{ tag }}</el-tag>
            </div>
          </div>
          <el-empty v-else description="尚无速览（可在卡片上点「分析」）" :image-size="60" />
        </section>

        <!-- Tab: 视频理解 -->
        <section v-show="detailTab === 'understand'" class="dt-pane">

        <p class="dt-hint vision-hint">
          视频理解把整段视频经模型的视频输入接口送入，需要模型真能按时间顺序读画面；纯文本模型做不到。
          <router-link to="/models">前往模型接入</router-link>
        </p>

        <div v-if="understanding" class="understand">
          <p>
            <b>判类：</b>
            <el-tag size="small" type="success">{{ taxonomy[understanding.category] || understanding.category }}</el-tag>
            <span class="c-meta">置信度 {{ (understanding.category_confidence * 100).toFixed(0) }}%</span>
            <el-tag v-if="understanding.low_confidence" size="small" type="warning">低置信度</el-tag>
            <span v-if="understanding.evidence_class" class="ev-pill" :class="`ev-${understanding.evidence_class}`">
              {{ EVIDENCE_LABELS[understanding.evidence_class] || '靠话' }}
            </span>
            <span v-if="(understanding.chunk_count || 1) > 1" class="c-meta">
              分 {{ understanding.chunk_count }} 块理解后汇总
            </span>
          </p>
          <p class="c-meta">{{ understanding.category_reason }}</p>
          <p v-if="understanding.summary"><b>概述：</b>{{ understanding.summary }}</p>
          <div v-if="understanding.dimensions && Object.keys(understanding.dimensions).length" class="dims">
            <div v-for="(v, k) in understanding.dimensions" :key="k" class="dim">
              <span class="dim-k">{{ dimensionName(k) }}</span>
              <span class="dim-v">{{ fmtVal(v) }}</span>
            </div>
          </div>
          <!-- 候选片段：信号驱动的选段结果，带入选依据 -->
          <div v-if="understanding.moments?.length" class="moment-block">
            <div class="moment-head">
              <b>候选片段</b>
              <span class="c-meta">ffmpeg 测得的响度 / 镜头切换 / 运动量融合而成，非模型推测</span>
            </div>
            <div class="moment-list">
              <div v-for="(m, i) in understanding.moments" :key="i" class="moment-row">
                <span class="moment-time">{{ fmtSec(m.start) }}–{{ fmtSec(m.end) }}</span>
                <span class="moment-bar">
                  <span class="moment-bar-fill" :style="{ width: momentBarWidth(m.score) }" />
                </span>
                <span class="moment-score">{{ (m.score ?? 0).toFixed(2) }}</span>
                <span class="moment-drivers">
                  <span v-for="(v, k) in (m.drivers || {})" :key="k" class="driver" :title="`${driverLabel(k)}：${v}`">
                    {{ driverLabel(k) }}
                  </span>
                </span>
              </div>
            </div>
          </div>

          <!-- 通篇视听信号：整片响度曲线，用来判断节奏与高能区分布 -->
          <div v-if="understanding.signals?.loudness_curve?.length" class="signal-block">
            <div class="moment-head">
              <b>通篇视听信号</b>
              <span class="c-meta">{{ fmtSec(understanding.signals.duration) }} · 镜头切换 {{ understanding.signals.cut_times?.length || 0 }} 次</span>
            </div>
            <div class="signal-strip" role="img" :aria-label="`响度曲线，共 ${signalCells.length} 格，每格取若干秒的峰值`">
              <span
                v-for="(cell, i) in signalCells"
                :key="i"
                class="signal-cell"
                :style="{ height: cell.height, background: cell.color }"
                :title="`${fmtSec(cell.t)} · 响度 ${cell.value} dB`"
              />
            </div>
            <div class="signal-legend">
              <span class="c-meta">响度</span>
              <span class="legend-swatch" style="background: color-mix(in oklab, var(--accent) 12%, var(--surface-2))" />低
              <span class="legend-swatch" style="background: color-mix(in oklab, var(--accent) 55%, var(--surface-2))" />中
              <span class="legend-swatch" style="background: var(--accent)" />高
              <span class="grow" />
              <span class="c-meta">{{ signalCells.length }} 格 · 每格取峰值</span>
            </div>
            <p v-if="understanding.signals.errors?.length" class="c-meta">
              部分信号未采到（{{ understanding.signals.errors.join('；') }}），其余仍可用。
            </p>
          </div>

          <p v-if="understanding.timeline?.length" class="c-meta">
            时间线：<template v-for="(e, i) in understanding.timeline" :key="i">{{ e.t }}s {{ e.event }}<template v-if="i < understanding.timeline.length - 1"> · </template></template>
          </p>
          <p class="c-meta">模型 {{ understanding.model }} · 版本 {{ understanding.prompt_version }}</p>
          <p v-if="understanding.error" class="err">{{ understanding.error }}</p>
        </div>
        <p v-else-if="proc.understand_status === 'error'" class="err">理解失败：{{ understandError || detail.status?.error }}</p>
        </section>

        <!-- Tab: 评论 -->
        <section v-show="detailTab === 'comments'" class="dt-pane">
          <p class="comment-total">评论总数 {{ detail?.metrics?.comment ?? '—' }}</p>
          <div v-if="comments.length">
            <div v-for="c in comments" :key="c.comment_id" class="comment">
              <div class="c-head">
                <b>{{ c.nickname || '匿名' }}</b>
                <span class="c-meta">{{ c.ip_location }} · 赞 {{ c.like_count }}<template v-if="fmtTime(c.created_at)"> · {{ fmtTime(c.created_at) }}</template></span>
              </div>
              <div class="c-body">{{ c.content }}</div>
            </div>
            <el-button v-if="comments.length < commentTotal" text @click="loadMoreComments">加载更多</el-button>
          </div>
          <p v-else class="comment-hint">该作品评论数或点赞数未达抓取门槛，仅显示数量。</p>
        </section>

        <!-- Tab: 爆款拆解 -->
        <section v-show="detailTab === 'breakdown'" class="dt-pane">
        <p class="dt-hint vision-hint">
          爆款拆解读的是转录和「视频理解」产出的结构化描述，自己不看画面；需要视觉的是前置的视频理解。
          前置没完成时会先排队，完成后自动继续。
          <router-link to="/models">前往模型接入</router-link>
        </p>
        <p class="dt-hint">
          <b>深度报告</b>：手动触发的完整拆解，会综合转录、视频理解、评论与后端算好的互动数据，
          产出「为什么火 + 怎么复刻」。它比「分析」速览更慢、更费 token，但结论更完整。
        </p>
        <div class="bd-actions">
          <el-button
            size="small"
            type="primary"
            :loading="bdBusy"
            :disabled="bdBusy || isBdActive() || !!bdClaim"
            @click="runBreakdown(!!breakdown)"
          >
            {{ breakdown ? '重新拆解' : '生成爆款拆解' }}
          </el-button>
          <el-tag v-if="bdClaim" size="small" type="warning">已认领</el-tag>
          <el-tag v-else-if="isBdActive()" size="small" type="warning">
            {{ bdExternal ? '等待外部处理' : '拆解中…' }}
          </el-tag>
          <el-tag v-else-if="bdStatus === 'waiting_prerequisite'" size="small" type="info">等待前置步骤</el-tag>
          <el-tag v-else-if="bdStatus === 'error'" size="small" type="danger">失败</el-tag>
          <span class="c-meta">复用转录 / 视频理解 / 评论 / 指标，产出「为什么火 + 怎么复刻」</span>
        </div>

        <!-- 外部认领中：按钮禁用必须给出原因，否则用户只会反复点、以为点了没反应 -->
        <p v-if="bdClaim" class="bd-state bd-state-claim">
          <b>{{ bdClaim.agent_name }}</b> 已接管这条素材，租约剩余
          <b>{{ bdClaim.remaining_minutes }}</b> 分钟（到期未被接管前，平台不会再排给它人）。
          这期间按钮不可用：重复触发只会产生一条排队记录，不会加快结果。
        </p>
        <!-- 外部等待态：不能用 isBdActive() 判定。页面重新打开时 bdRequested 为
             false、状态是 pending，isBdActive() 恰好为 false——最需要说明「为什么
             没动」的时刻反而一句话都没有。按执行器 + 状态判断才覆盖得到。 -->
        <p v-else-if="bdExternal && bdWaitingExternal" class="bd-state">
          等待外部 Agent 认领。平台已经把料准备好（转录、视频理解、指标、评论），
          外部认领后按契约回传报告。没人认领时到点会自动回收，不需要你处理。
          <router-link to="/ai">查看怎么接入 Agent</router-link>
        </p>
        <p v-if="bdStatus === 'waiting_prerequisite'" class="dt-hint">
          拆解需要先完成转录和视频理解；完成后会自动继续，不需要重复点击。
        </p>
        <p v-if="bdStatus === 'error' && bdError" class="err">{{ bdError }}</p>

        <div v-if="breakdown" class="bd-report">
          <div class="bd-head">
            <el-progress type="dashboard" :percentage="Math.round(breakdown.score || 0)" :width="96" />
            <div class="bd-verdict">
              <p class="bd-verdict-text">{{ breakdown.verdict || '（无结论）' }}</p>
              <p class="c-meta">
                <!-- 产出方必须显示：同一条素材可能先后被外部 agent 与平台兜底跑过，
                     只说「模型」会让用户分不清这份报告是谁做的、能不能信这个契约版本。 -->
                <span class="producer" :class="{ ext: isExternalReport, fb: isFallbackReport }">
                  {{ producerLabel }}
                </span>
                · 模型 {{ breakdown.model || '—' }}
                <template v-if="breakdown.prompt_version"> · 提示词 {{ breakdown.prompt_version }}</template>
                <template v-if="breakdown.contract_version"> · 契约 {{ breakdown.contract_version }}</template>
                <el-tag v-if="breakdown.understanding_available === false" size="small" type="warning">无视频理解（降级报告）</el-tag>
              </p>
            </div>
          </div>

          <!-- 判据命中：回答「这条凭什么算爆点」，每条都要能指回具体依据 -->
          <div v-if="breakdown.sections?.hook_matches?.length" class="bd-block">
            <h4>命中的爆点判据</h4>
            <div class="hm-list">
              <div v-for="(h, i) in breakdown.sections.hook_matches" :key="i" class="hm-row">
                <span class="hm-name">{{ criterionName(h.criterion) }}</span>
                <span v-if="h.segment" class="hm-seg">{{ h.segment }}</span>
                <span class="hm-evidence">{{ h.evidence }}</span>
              </div>
            </div>
          </div>

          <div v-if="breakdown.sections?.hook" class="bd-block">
            <h4>开场钩子</h4>
            <p v-if="breakdown.sections.hook.first_line"><b>首句台词：</b>{{ breakdown.sections.hook.first_line }}</p>
            <p v-if="breakdown.sections.hook.first_frame"><b>首帧画面：</b>{{ breakdown.sections.hook.first_frame }}</p>
            <p>
              <el-tag v-if="breakdown.sections.hook.hook_type" size="small">{{ breakdown.sections.hook.hook_type }}</el-tag>
              <span class="c-meta">{{ breakdown.sections.hook.why }}</span>
            </p>
          </div>

          <div v-if="breakdown.sections?.structure?.length" class="bd-block">
            <h4>内容结构</h4>
            <el-table :data="breakdown.sections.structure" size="small" border>
              <el-table-column prop="segment" label="时间段" width="110" />
              <el-table-column prop="role" label="作用" width="90" />
              <el-table-column prop="summary" label="概述" show-overflow-tooltip />
            </el-table>
          </div>

          <div v-if="breakdown.sections?.pacing" class="bd-block">
            <h4>节奏</h4>
            <p v-if="breakdown.sections.pacing.emotion_curve"><b>情绪曲线：</b>{{ breakdown.sections.pacing.emotion_curve }}</p>
            <p v-if="breakdown.sections.pacing.pattern_interrupts?.length">
              <b>变化点：</b>
              <template v-for="(x, i) in breakdown.sections.pacing.pattern_interrupts" :key="i">{{ x }}<template v-if="i < breakdown.sections.pacing.pattern_interrupts.length - 1">；</template></template>
            </p>
            <p v-if="breakdown.sections.pacing.re_engagement_points?.length">
              <b>二次拉回：</b>{{ breakdown.sections.pacing.re_engagement_points.join('、') }} 秒
            </p>
          </div>

          <div v-if="breakdown.sections?.script" class="bd-block">
            <h4>文案</h4>
            <p v-if="breakdown.sections.script.money_lines?.length"><b>金句：</b>{{ breakdown.sections.script.money_lines.join('；') }}</p>
            <p v-if="breakdown.sections.script.reusable_phrases?.length"><b>可复用句式：</b>{{ breakdown.sections.script.reusable_phrases.join('；') }}</p>
          </div>

          <div v-if="breakdown.sections?.psych_triggers?.length" class="bd-block">
            <h4>心理触发</h4>
            <el-tag v-for="(p, i) in breakdown.sections.psych_triggers" :key="i" size="small" style="margin-right: 6px">{{ p }}</el-tag>
          </div>

          <div v-if="breakdown.sections?.cta" class="bd-block">
            <h4>行动号召（CTA）</h4>
            <p>
              <el-tag v-if="breakdown.sections.cta.type" size="small">{{ breakdown.sections.cta.type }}</el-tag>
              <span v-if="breakdown.sections.cta.placement" class="c-meta">位置：{{ breakdown.sections.cta.placement }}</span>
            </p>
          </div>

          <div v-if="hasCommentInsights" class="bd-block">
            <h4>评论洞察</h4>
            <p v-if="breakdown.comment_insights.top_themes?.length"><b>热门话题：</b>{{ breakdown.comment_insights.top_themes.join('；') }}</p>
            <p v-if="breakdown.comment_insights.controversies?.length"><b>争议点：</b>{{ breakdown.comment_insights.controversies.join('；') }}</p>
            <p v-if="breakdown.comment_insights.questions?.length"><b>可回复问题：</b>{{ breakdown.comment_insights.questions.join('；') }}</p>
          </div>

          <div v-if="breakdown.data_context" class="bd-block">
            <h4>数据上下文 <span class="c-meta">（后端确定性计算）</span></h4>
            <div class="bd-metrics">
              <div class="bd-metric"><span class="dim-k">播放</span><span>{{ fmtNum(breakdown.data_context.play) }}</span></div>
              <div class="bd-metric"><span class="dim-k">点赞</span><span>{{ fmtNum(breakdown.data_context.like) }}</span></div>
              <div class="bd-metric"><span class="dim-k">评论</span><span>{{ fmtNum(breakdown.data_context.comment) }}</span></div>
              <div class="bd-metric"><span class="dim-k">播放 / 中位数</span><span>{{ fmtMult(breakdown.data_context.play_vs_median) }}</span></div>
              <div class="bd-metric"><span class="dim-k">点赞 / 中位数</span><span>{{ fmtMult(breakdown.data_context.like_vs_median) }}</span></div>
              <div class="bd-metric"><span class="dim-k">互动率</span><span>{{ fmtPct(breakdown.data_context.engagement_rate) }}</span></div>
              <div class="bd-metric"><span class="dim-k">分位</span><span>{{ fmtPct(breakdown.data_context.percentile, 0) }}</span></div>
            </div>
          </div>

          <div v-if="breakdown.sections?.blueprint?.length" class="bd-block">
            <h4>复刻蓝图</h4>
            <ol class="bd-list"><li v-for="(x, i) in breakdown.sections.blueprint" :key="i">{{ x }}</li></ol>
          </div>

          <div v-if="breakdown.sections?.replication_tips?.length" class="bd-block">
            <h4>落地建议</h4>
            <ul class="bd-list"><li v-for="(x, i) in breakdown.sections.replication_tips" :key="i">{{ x }}</li></ul>
          </div>
        </div>
        <el-empty v-else-if="!isBdActive() && bdStatus !== 'error'" description="尚无拆解报告" :image-size="60" />
        </section>
      </div>
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
// 显式组件名：Layout 的 keep-alive include 按组件名匹配，切页返回时保留本页数据。
defineOptions({ name: 'AssetsPage' })
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { ElMessageBox } from 'element-plus/es/components/message-box/index.mjs'
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import PlatformMark from '../components/PlatformMark.vue'
import PagedBar from '../components/PagedBar.vue'
import SafeHtml from '../components/SafeHtml.vue'
import { apiCall, apiCallWithMeta } from '../api'
import { formatDate, formatDateTime, formatMonthDayTime } from '../utils/time'
import { safeExternalUrl } from '../utils/safeUrl'
import { coverSrc, localAssetUrl, mediaSrc } from '../demo/runtime'
import type { AssetCard, AssetCommentPage, AssetDetail } from '../api.generated'

const route = useRoute()
const router = useRouter()

// 「去配置模型」走 router 而不是 href：素材详情是抽屉，整页跳转会丢掉当前列表页
// 与筛选条件，用户配完回来找不到刚才那条素材。
function goModels() {
  router.push('/models')
}

const assets = ref<AssetCard[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = 60
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))
const selected = ref<AssetCard[]>([])
const loading = ref(false)
const drawer = ref(false)
const detail = ref<AssetDetail | null>(null)
// 详情抽屉的横向 tab（详情页内容较多，拆成并列 tab 而不是纵向长滚动）
const detailTab = ref<'files' | 'transcript' | 'analysis' | 'understand' | 'comments' | 'breakdown'>('files')
const detailTabs = computed(() => [
  { k: 'files', label: '文件 / 链接' },
  { k: 'transcript', label: '转录' },
  { k: 'analysis', label: '分析速览' },
  { k: 'understand', label: '视频理解' },
  { k: 'comments', label: '评论', count: commentTotal.value || undefined },
  { k: 'breakdown', label: '爆款拆解 · 深度' },
])
const filters = reactive({
  platform: '',
  account_id: null as number | null,
  transcribe_status: '',
  content_type: '',
  category: '',
  sort: 'published_at',
})
const accounts = ref<Array<{ id: number; platform: string; display_name: string }>>([])
const filteredAccounts = computed(() =>
  accounts.value.filter((a) => !filters.platform || a.platform === filters.platform),
)

async function loadAccounts() {
  const data = await apiCall('list_accounts_api_accounts_get')
  accounts.value = data
}

/** 封面加载失败的素材 id：失败后退回类型占位符，不再显示破图。 */
const failedCovers = reactive(new Set<string>())
function coverFailed(id: string) { return failedCovers.has(id) }
function markCoverFailed(id: string) { failedCovers.add(id) }
const authorAvatarUrl = (a: AssetCard) => localAssetUrl(a.author_avatar_url)

const typeTabs = [
  { k: '', label: '全部' },
  { k: 'video', label: '视频' },
  { k: 'article', label: '文章' },
]
const contentTypes = [
  { value: 'video', label: '视频' },
  { value: 'article', label: '文章' },
  { value: 'answer', label: '回答' },
  { value: 'image', label: '图文' },
]
function setType(k: string) {
  filters.content_type = k
  reloadFromFirstPage()
}

// 卡片选集：默认只在已选或已有勾选时显示勾选框
const pickMode = ref(false)
function isPicked(a: AssetCard) {
  return selected.value.some((x) => x.asset_id === a.asset_id)
}
function togglePick(a: AssetCard) {
  const i = selected.value.findIndex((x) => x.asset_id === a.asset_id)
  if (i >= 0) selected.value.splice(i, 1)
  else selected.value.push(a)
}

// 视频播放 / 文章阅读
const player = ref<AssetCard | null>(null)
const article = ref<any>(null)
function openPlayer(a: AssetCard) {
  player.value = a
}
async function openArticle(assetId: number) {
  const data = await apiCall('get_article_api_assets__asset_id__article_get', { asset_id: assetId })
  article.value = data
}

// 封面即入口：视频点开播放（需已下载），文章点开阅读（有正文即可）。
function canOpen(a: AssetCard) {
  return a.content_type === 'video' ? !!a.playable : true
}
function coverHint(a: AssetCard) {
  if (a.content_type === 'video') return a.playable ? '点击封面播放' : '未下载，无法播放'
  return '点击封面阅读'
}
function onCoverClick(a: AssetCard) {
  if (!canOpen(a)) return
  if (a.content_type === 'video') openPlayer(a)
  else openArticle(a.asset_id)
}
// 已转录 / 已分析：决定按钮显示「转录」还是「重新转录」。
function isTranscribed(a: AssetCard) {
  return a.transcribe_status === 'done'
}
function isAnalyzed(a: AssetCard) {
  return a.analyze_status === 'done'
}
// 同步时间在卡片里只到分钟，避免 04:09:55 被截断成 04:0…
function fmtMinute(v: string | null | undefined) {
  return formatMonthDayTime(v)
}

// 互动指标（赞/评/藏）：平台没返回时为 null，真实 0 仍应可见。
function hasEngagement(a: AssetCard) {
  const m = a.metrics || {}
  return [m.like, m.comment, m.favorite].some(hasMetric)
}

function hasMetric(v: any) {
  return v !== null && v !== undefined
}

// 视频的 play 为 null 表示平台没有给出播放数（不是实测 0）。文章/回答本来
// 没有播放指标，不能显示成抓取失败。
function playUnknown(a: AssetCard) {
  return a.content_type === 'video' && (a.metrics?.play === null || a.metrics?.play === undefined)
}

const importDialog = ref(false)
const importUrl = ref('')
const importing = ref(false)

const comments = ref<AssetCommentPage['comments']>([])
const commentTotal = ref(0)
const commentOffset = ref(0)

// 分档加工
const proc = reactive<any>({ understand_status: '', use_cover: false, force_category: '' })
const understanding = ref<any>(null)
const understandError = ref('')
const taxonomy = ref<Record<string, string>>({})
const commonDimensions = ref<any[]>([])
const dimensionNames = ref<Record<string, string>>({})
// 「判类默认用封面」全局默认值（来自设置页 process_use_cover），
// 抽屉打开时用它初始化勾选框，否则设置页开关没有消费方（回归修复）。
const globalUseCover = ref(false)
const procBusy = ref(false)
const pipelineSteps = ref<any[]>([])

let procTimer: number | undefined

// 爆款拆解：报告 / 状态 / 轮询。
const breakdown = ref<any>(null)
const bdStatus = ref('')
const bdError = ref('')
const bdBusy = ref(false)
// 外部认领状态（谁在做、还剩多久）。非空即「已接管」，按钮要禁用并说明原因。
const bdClaim = ref<{ agent_name: string; remaining_minutes: number; lease_until: string | null; attempts: number } | null>(null)
// 当前执行器。来自同一条 GET 响应，避免再调一次设置接口而出现状态不一致的窗口。
const bdExternal = ref(false)
// 本次会话是否已点过「生成/重新拆解」。GET 对「从未生成」也返回 pending，
// 靠它区分「排队中」与「尚未生成」，避免未请求就显示「拆解中」（UX 修正）。
const bdRequested = ref(false)
let bdTimer: number | undefined
let bdInterval = 0

// 加工中状态：需轮询等待 worker 完成。
const ACTIVE_STATUS = ['pending', 'doing']
function isProcActive() {
  return ACTIVE_STATUS.includes(proc.understand_status)
}
function stopProcPoll() {
  if (procTimer) { clearInterval(procTimer); procTimer = undefined }
}
function syncProcTimer() {
  if (drawer.value && detail.value && isProcActive()) {
    if (!procTimer) procTimer = window.setInterval(() => loadProcess(detail.value.asset_id), 3000)
  } else {
    stopProcPoll()
  }
}

// 是否在途：本地已请求（pending/doing）或服务端明确 doing 才轮询。
function isBdActive() {
  if (bdStatus.value === 'doing') return true
  if (bdStatus.value === 'queued' || bdStatus.value === 'running') return true
  return bdRequested.value && bdStatus.value === 'pending'
}
function stopBdPoll() {
  if (bdTimer) { clearInterval(bdTimer); bdTimer = undefined }
  bdInterval = 0
}

/** 外部模式下的「排队中」：没人认领，也不是本地在跑。
 *
 * 单独成一个判断，因为三处地方要用同一套口径：状态说明文案、轮询节奏、
 * 按钮可用性。任何一处换成 ``isBdActive()``，重新打开页面时都会判错
 * （``bdRequested`` 只在本次会话点过按钮后才为 true）。
 */
const bdWaitingExternal = computed(
  () => bdExternal.value && bdStatus.value === 'pending' && !bdClaim.value,
)

/** 报告是不是外部 Agent 交的。``produced_by`` 形如 ``external:<agent>``。 */
const isExternalReport = computed(() => (breakdown.value?.produced_by || '').startsWith('external:'))
/** 报告是不是「外部没人回传、平台补跑」的那一份。 */
const isFallbackReport = computed(() => (breakdown.value?.produced_by || '') === 'internal:fallback')

/** 产出方的一句话标签。
 *
 * 平台正常 / 平台兜底 / 外部（附 agent 名）三种含义完全不同：兜底那份要让
 * 用户知道「外部没人接，平台自己做了」，否则会误以为外部链路一直正常。
 */
const producerLabel = computed(() => {
  const raw = breakdown.value?.produced_by || ''
  if (raw.startsWith('external:')) return `外部 Agent · ${raw.slice('external:'.length) || '未知'}`
  if (raw === 'internal:fallback') return '平台兜底（外部无人回传）'
  if (raw === 'internal') return '平台模型'
  return raw ? `产出方 ${raw}` : '产出方未知'
})
function syncBdTimer() {
  // 平台自己在前置（转录/理解）里干活：这部分变化快，用户盯着进度。
  const hasInFlightStep = pipelineSteps.value.some((step: any) =>
    ['queued', 'running', 'ready'].includes(step.status))
  // 外部模式下有两种「等」都要继续看：没人认领（要发现有人接单）和已被认领
  // （要发现报告回来了）。
  const waitingOnAgent = bdExternal.value && (bdWaitingExternal.value || !!bdClaim.value)
  // 关键：认领后 bdStatus 是 doing，``isBdActive()`` 为 true——但它表示
  // 「某个外部 Agent 在做」，不是「本机在跑」。按 isBdActive() 给 3 秒会让
  // 页面在等别人干活时每 3 秒刷一次接口，既白耗请求，也让「等待」看起来像在忙。
  const localWork = !waitingOnAgent && (isBdActive() || hasInFlightStep)
  // 本机在跑：3 秒。等外部：15 秒（认领/回传是分钟级的）。
  const want = localWork ? 3000 : waitingOnAgent ? 15000 : 0
  if (want && drawer.value && detail.value) {
    if (bdTimer && bdInterval === want) return
    stopBdPoll()
    bdInterval = want
    bdTimer = window.setInterval(() => loadBreakdown(detail.value.asset_id), want)
  } else {
    stopBdPoll()
  }
}

const procStatusText: Record<string, string> = {
  pending: '待处理', doing: '进行中', done: '完成', error: '失败',
  // 「平台不做这一步」不是失败。用「已跳过」而不是「未开始」：未开始读作还没轮到，
  // 用户会一直等一个永远不会来的加工（NAS 上实测过 277 条这种）。
  skipped: '已跳过',
}
function sStatus(v: string) { return procStatusText[v] ?? (v || '—') }

// 跳过原因码 → 人话。按码翻译而不是匹配文案：码是稳定契约，文案会改。
// 空字符串是守卫，不是遗漏：``skip_reason`` 只在 skipped 时非空。
const SKIP_REASON_TEXT: Record<string, string> = {
  executor_off: '视频理解已在设置里关闭',
  left_empty: '模型已留空，这一步不运行',
  no_assignment: '没有分配模型',
  no_base_url: '模型供应商没填地址',
  model_unusable: '已分配的模型当前不可用',
}
const WORK_TYPE_LABELS: Record<string, string> = {
  text_analysis: '文字分析', cover_classify: '封面判类',
  video_understanding: '视频理解', prefilter: '初筛模型',
}
function skipReasonText(reason: string) {
  if (!reason) return ''
  if (reason.startsWith('blocked_by:')) {
    return `前置「${stepLabel(reason.slice('blocked_by:'.length))}」被跳过`
  }
  // 「指定槽位缺模型」的码带槽位名（``slot:text_analysis:left_empty``）：
  // 同一句「已留空」挂在不同槽位上，用户要能一眼看出该去改哪一行。
  if (reason.startsWith('slot:')) {
    const [, slot, why] = reason.split(':')
    const label = WORK_TYPE_LABELS[slot] || slot
    const what = why === 'left_empty' ? '已留空' : '没有分配模型'
    return `${label}${what}，这一步不运行`
  }
  return SKIP_REASON_TEXT[reason] || reason
}
// 缺模型类原因 → 去模型接入页。用户点「为什么没跑」时能直接落到能改的地方，
// 而不是自己从设置里翻出「工作分配」。
const SETUP_REASONS = new Set(['no_assignment', 'no_base_url', 'model_unusable'])
function skipNeedsSetup(reason: string) {
  return SETUP_REASONS.has(reason)
}

const STEP_LABELS: Record<string, string> = {
  transcribe: '语音转文字', analyze: '分析速览', understand_video: '视频理解', breakdown: '爆款拆解',
}
function stepLabel(v: string) { return STEP_LABELS[v] || v }
const STEP_STATE_TEXT: Record<string, string> = {
  waiting_prerequisite: '等待前置', ready: '待入队', queued: '排队中',
  running: '进行中', done: '完成', error: '失败', skipped: '已跳过',
  // 平台不做，但有人在替它做。和「已跳过」的区别只有一点：它还会完成。
  external: '等 Agent 认领',
}
function stepStateText(v: string) { return STEP_STATE_TEXT[v] || v }
function stepTone(v: string) {
  return ({
    done: 'ok', error: 'bad', running: 'run', queued: 'warn',
    waiting_prerequisite: 'wait',
    // 跳过与外派都不是故障：用中性色（``mute``），红色留给真的失败了的那一步。
    // 把「你还没配模型」画成红色，是这份界面过去最误导人的地方。
    skipped: 'mute', external: 'mute',
  } as Record<string, string>)[v] || ''
}

function dimensionName(key: string) {
  return dimensionNames.value[key] || key
}
function fmtVal(v: any) {
  if (v === null || v === undefined || v === '') return '—'
  return typeof v === 'object' ? JSON.stringify(v, null, 0) : String(v)
}

// 档位取值 -> 中文（两档：basic 普通 / advanced 高级）。
const tierNames: Record<string, string> = { basic: '普通（转录）', advanced: '高级（视频理解）' }
function tierLabel(tier: string | undefined) {
  return tier ? (tierNames[tier] ?? tier) : '未加工'
}

// 维度 key -> 中文名：合并通用维度 + 各类型专属维度。
function buildDimensionNames(common: any[], prompts: Record<string, any>) {
  const names: Record<string, string> = {}
  for (const d of common || []) if (d?.key) names[d.key] = d.name
  for (const spec of Object.values(prompts || {})) {
    for (const d of (spec as any)?.dimensions || []) if (d?.key) names[d.key] = d.name
  }
  dimensionNames.value = names
}

async function loadConfig(force = false) {
  if (!force && commonDimensions.value.length) return
  try {
    const data = await apiCall('get_process_settings_api_api_system_process_settings_get')
    taxonomy.value = data.taxonomy || {}
    commonDimensions.value = data.common_dimensions || []
    buildDimensionNames(commonDimensions.value, data.type_prompts || {})
    globalUseCover.value = !!data.use_cover
  } catch { /* 设置不可用不阻塞详情 */ }
}

async function loadProcess(assetId: number, opts: { resetInputs?: boolean } = {}) {
  await loadConfig(opts.resetInputs)
  if (opts.resetInputs) {
    proc.use_cover = globalUseCover.value
    proc.force_category = ''
  }
  understanding.value = null
  understandError.value = ''
  const u = await apiCall('get_understanding_api_assets__asset_id__understanding_get', { asset_id: assetId })
  proc.understand_status = u.understand_status
  if (detail.value?.status && u.process_tier) detail.value.status.tier = u.process_tier
  understanding.value = u.status === 'pending' ? null : u
  understandError.value = u.error || ''
  syncProcTimer()
}

async function runProcess(tier: string) {
  if (!detail.value || procBusy.value) return
  // 「普通」档就是转录，和卡片上的「转录」按钮是同一条依赖链，
  // 必须过同一个能力闸门，否则单条挡住了、详情页还能绕过。
  if (tier === 'basic' && !(await ensureTranscribeReady())) return
  procBusy.value = true
  try {
    await apiCall('enqueue_process_api_assets__asset_id__process_post', { asset_id: detail.value.asset_id }, { body: {
      tier,
      force_category: proc.force_category || undefined,
      use_cover: proc.use_cover,
    } })
    ElMessage.success('已加入队列')
    await loadProcess(detail.value.asset_id)
  } finally {
    procBusy.value = false
  }
}

async function runReclassify() {
  if (!detail.value || !proc.force_category || procBusy.value) return
  procBusy.value = true
  try {
    await apiCall('enqueue_reclassify_api_assets__asset_id__reclassify_post', { asset_id: detail.value.asset_id }, { body: {
      force_category: proc.force_category,
      use_cover: proc.use_cover,
    } })
    ElMessage.success('已按新类型重跑')
    await loadProcess(detail.value.asset_id)
  } finally {
    procBusy.value = false
  }
}

// ---- 爆款拆解 ----
const hasCommentInsights = computed(() => {
  const ci = breakdown.value?.comment_insights
  if (!ci) return false
  return ['top_themes', 'controversies', 'questions'].some((k) => ci[k]?.length)
})

async function loadHookCriteria() {
  try {
    const data = await apiCall('get_breakdown_settings_api_api_system_breakdown_settings_get')
    const map: Record<string, string> = {}
    for (const c of data.hook_criteria || []) {
      if (c && typeof c.id === 'string') map[c.id] = String(c.name || c.id)
    }
    hookCriteria.value = map
  } catch {
    // 判据名只是展示装饰，取不到就把 id 原样显示，不阻断报告
  }
}

async function loadBreakdown(assetId: number) {
  const data = await apiCall('get_breakdown_api_assets__asset_id__breakdown_get', { asset_id: assetId })
  const breakdownStep = data.pipeline?.steps?.find((row: any) => row.step === 'breakdown')
  // The domain row is the source of truth for terminal success/failure.  A
  // workflow step may still say queued/waiting while the worker has already
  // recorded a terminal error; letting the step win hides the error card.
  bdStatus.value = ['done', 'error'].includes(data.status)
    ? data.status
    : (breakdownStep?.status || data.status)
  pipelineSteps.value = data.pipeline?.steps || []
  if (data.status === 'done') {
    breakdown.value = data
    bdError.value = ''
    bdClaim.value = null
    bdExternal.value = false
  } else {
    breakdown.value = null
    bdError.value = data.error || breakdownStep?.error || ''
    bdClaim.value = data.claim || null
    bdExternal.value = data.executor === 'external'
  }
  syncBdTimer()
}

async function runBreakdown(force: boolean) {
  if (!detail.value || bdBusy.value) return
  bdBusy.value = true
  bdRequested.value = true
  try {
    await apiCall('enqueue_breakdown_api_assets__asset_id__breakdown_post', { asset_id: detail.value.asset_id }, {
      body: { force },
    })
    ElMessage.success('已加入拆解队列')
    await loadBreakdown(detail.value.asset_id)
  } finally {
    bdBusy.value = false
  }
}

function fmtNum(v: any) {
  if (v === null || v === undefined) return '—'
  return Number(v).toLocaleString('zh-CN')
}
function fmtMult(v: any) {
  if (!v) return '—'
  return `${Number(v).toFixed(2)}×`
}
function fmtPct(v: any, digits = 1) {
  if (v === null || v === undefined) return '—'
  return `${(Number(v) * 100).toFixed(digits)}%`
}

async function doImport() {
  if (!importUrl.value.trim()) return
  importing.value = true
  try {
    await apiCall('import_article_api_imports_wechat_article_post', {}, {
      body: { url: importUrl.value.trim() },
    })
    ElMessage.success('导入成功')
    importDialog.value = false
    importUrl.value = ''
    await load()
  } finally {
    importing.value = false
  }
}

const statusText: Record<string, string> = {
  pending: '待处理', downloading: '下载中', transcribing: '转录中', analyzing: '分析中', done: '完成', error: '失败',
}
function s(v: string) { return statusText[v] ?? v }
// 只有真正的失败才给红色。``skipped`` 落在默认的 info（中性灰）上——
// 「没配模型」不是故障，画成红色会让用户以为系统坏了。
function t(v: string) { return ({ done: 'success', error: 'danger' } as Record<string, string>)[v] ?? 'info' }

// 卡片展示用格式化
const PLATFORM_LABELS: Record<string, string> = {
  douyin: '抖音', bilibili: 'B站', kuaishou: '快手', zhihu: '知乎',
  xhs: '小红书', wechat_mp: '微信公众号',
}
function platformLabel(p: string) {
  return PLATFORM_LABELS[p] || p || '未知'
}
const TYPE_LABELS: Record<string, string> = { video: '视频', article: '文章', answer: '回答', image: '图文' }
function typeLabel(t: string) {
  return TYPE_LABELS[t] || t || '内容'
}
function statusTone(v: string) {
  return ({ done: 'ok', error: 'bad' } as Record<string, string>)[v] || ''
}
function mmss(sec: number) {
  const s = Math.max(0, Math.round(sec))
  const m = Math.floor(s / 60)
  return `${String(m).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
}
function compact(v: any) {
  if (v === null || v === undefined || v === '') return '—'
  const n = Number(v || 0)
  if (n >= 1e8) return `${(n / 1e8).toFixed(1)}亿`
  if (n >= 1e4) return `${(n / 1e4).toFixed(1)}万`
  return String(n)
}
function bytes(v: any) {
  const n = Number(v || 0)
  if (n <= 0) return '—'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  let x = n
  while (x >= 1024 && i < units.length - 1) { x /= 1024; i += 1 }
  return `${x.toFixed(i >= 3 ? 2 : 0)} ${units[i]}`
}
function fmtDate(v: string | null | undefined) {
  return formatDate(v)
}
// 分类中文名（来自系统设置的类型目录）
async function loadTaxonomy() {
  try {
    const data = await apiCall('get_process_settings_api_api_system_process_settings_get')
    taxonomy.value = data.taxonomy || {}
  } catch { /* 不阻塞列表 */ }
}
// 评论时间：后端为 UTC naive ISO（无 Z），补 'Z' 再按本地时区显示。
function fmtTime(v: string | null) {
  return formatDateTime(v, '')
}

// ---- 视频理解：证据类别 / 候选片段 / 视听信号 ----
// 与后端 app/core/evidence_class.py 的 EVIDENCE_LABELS 保持一致。
const EVIDENCE_LABELS: Record<string, string> = {
  words: '靠话（转录足以判断）',
  reaction: '靠现场反应',
  visual: '靠画面',
}
// 信号来源：融合时哪一路贡献最大。
const DRIVER_LABELS: Record<string, string> = {
  loud: '响度',
  cut: '切镜',
  motion: '运动',
}

// 判据 id -> 中文名。拆解报告只存 id（改了名称也还能对上），展示时再翻译。
const hookCriteria = ref<Record<string, string>>({})
/** 判据名；报告里的 id 已不在当前判据表里时原样显示 id，便于发现配置漂移。 */
function criterionName(id: string) {
  return hookCriteria.value[id] || id
}

/** 信号来源的中文名；未知来源原样显示（不隐藏后端口径变化）。 */
function driverLabel(key: string | number) {
  return DRIVER_LABELS[String(key)] || String(key)
}

/** 秒数 → m:ss；非法输入原样返回，避免把坏数据渲染成 0:00。 */
function fmtSec(v: any) {
  const num = Number(v)
  if (!Number.isFinite(num) || num < 0) return '—'
  const total = Math.round(num)
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`
}

// 候选片段的强度条：按本片最高分归一，避免固定阈值在不同素材上失真。
function momentBarWidth(score: any) {
  const list = (understanding.value?.moments || []).map((m: any) => Number(m?.score) || 0)
  const max = Math.max(1e-6, ...list)
  const pct = Math.max(0, Math.min(1, (Number(score) || 0) / max))
  return `${(pct * 100).toFixed(1)}%`
}

// 响度曲线降采样成固定宽度的格子。
// 一条 18 分钟的视频每秒一个点 = 1080 个 span，直接渲染既卡又没信息量
// （屏幕上也放不下 1080 个可辨别的格子）。按桶取均值压到 ~120 格。
const SIGNAL_BUCKETS = 120
const signalCells = computed(() => {
  const raw = understanding.value?.signals?.loudness_curve
  const nums = Array.isArray(raw) ? raw.map((x: any) => Number(x) || 0) : []
  if (!nums.length) return []
  const duration = Number(understanding.value?.signals?.duration) || nums.length
  const size = Math.max(1, Math.ceil(nums.length / SIGNAL_BUCKETS))
  // 响度是负 dB，且同一片素材的动态范围往往只有 8~10dB（口播 -14 ~ -6）。
  // 用「0 到最大值」做分母会让整条带子糊成一片纯色；
  // 改按本片的分位区间映射，才看得见「哪里比周围更响」。
  const buckets: { peak: number; t: number }[] = []
  for (let i = 0; i < nums.length; i += size) {
    const slice = nums.slice(i, i + size)
    // 用峰值而不是均值：均值会把一声短促的爆发稀释掉，而那正是要找的东西。
    const peak = slice.reduce((a, b) => (b > a ? b : a), -Infinity)
    buckets.push({ peak, t: (i / nums.length) * duration })
  }
  const sorted = buckets.map((b) => b.peak).sort((a, b) => a - b)
  const at = (q: number) => sorted[Math.min(sorted.length - 1, Math.floor(q * sorted.length))] ?? -70
  const lo = at(0.05)
  const hi = at(0.97)
  const span = Math.max(1, hi - lo)
  return buckets.map((b) => {
    const ratio = Math.max(0, Math.min(1, (b.peak - lo) / span))
    return {
      // 高度是主要编码（色差在窄动态范围下不可靠），颜色辅助强调强峰。
      height: `${Math.round(18 + ratio * 82)}%`,
      color: `color-mix(in oklab, var(--accent) ${Math.round(25 + ratio * 75)}%, var(--surface-3))`,
      t: b.t,
      value: Math.round(b.peak),
    }
  })
})

async function load(silent = false) {
  // silent：keep-alive 复用时的后台刷新，不显示遮罩，先展示缓存内容再默默更新。
  if (!silent) loading.value = true
  try {
    const { data, total: count } = await apiCallWithMeta('list_assets_api_assets_get', {
      ...filters,
      limit: pageSize,
      offset: (page.value - 1) * pageSize,
    })
    assets.value = data
    total.value = count
    // A deletion can shrink the result set under the current page.
    if (page.value > totalPages.value) {
      page.value = totalPages.value
      return load(silent)
    }
  } finally {
    if (!silent) loading.value = false
  }
}

function goPage(next: number) {
  page.value = Math.min(Math.max(1, next), totalPages.value)
  load()
}

// Any filter change starts a new result set, otherwise page 4 could show an
// empty page while page 1 has matches.
function reloadFromFirstPage() {
  page.value = 1
  load()
}

async function openDetail(id: number) {
  detail.value = await apiCall('get_asset_api_assets__asset_id__get', { asset_id: id })
  detailTab.value = 'files'
  drawer.value = true
  await loadComments(id)
  await loadProcess(id, { resetInputs: true })
  breakdown.value = null
  bdStatus.value = ''
  bdError.value = ''
  bdRequested.value = false
  bdClaim.value = null
  bdExternal.value = false
  await loadBreakdown(id)
  if (!Object.keys(hookCriteria.value).length) loadHookCriteria()
}

async function removeAsset() {
  if (!detail.value) return
  try {
    await ElMessageBox.confirm(
      '删除后素材会先从列表隐藏，worker 清理文件完成后才物理删除；确定继续？',
      '删除素材',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return // 用户取消
  }
  try {
    const data = await apiCall('delete_asset_api_assets__asset_id__delete', { asset_id: detail.value.asset_id })
    ElMessage.success(`已提交删除任务 #${data.job_id}`)
    drawer.value = false
    await load()
  } catch { /* axios 已提示 */ }
}

function closeDrawer() {
  stopProcPoll()
  stopBdPoll()
}

async function loadComments(assetId: number, reset = true) {
  if (reset) {
    comments.value = []
    commentOffset.value = 0
  }
  const data = await apiCall('list_comments_api_assets__asset_id__comments_get', {
    asset_id: assetId,
    limit: 50,
    offset: commentOffset.value,
  })
  comments.value = reset ? data.comments : [...comments.value, ...data.comments]
  commentTotal.value = data.total
  commentOffset.value = comments.value.length
}

async function loadMoreComments() {
  if (detail.value) await loadComments(detail.value.asset_id, false)
}

const ASSET_ACTIONS = {
  download: 'enqueue_download_api_assets__asset_id__download_post',
  transcribe: 'enqueue_transcribe_api_assets__asset_id__transcribe_post',
  analyze: 'enqueue_analyze_api_assets__asset_id__analyze_post',
} as const

// ---------------------------------------------------------------- 转写能力拦截
// 首发包**不含**语音转写所需的运行时（faster-whisper + FFmpeg）。用户点「转录」
// 时如果只是丢进队列，他会看到一个任务永远停在 pending，或者几秒后冒出一条
// 看不懂的后端报错——这就是交互黑洞。
// 所以点击时先查一次能力：缺依赖就弹出说明清楚「为什么不能转 / 要补什么 /
// 补完去哪」，绝不静默入队。
type Capability = {
  key: string
  label: string
  available: boolean
  required: boolean
  detail: string
  fix: string
  /** 面向普通用户的一句话说明（"为什么现在用不了"）。 */
  user_message?: string
}

// 缓存一次即可：能力在进程生命周期内不会变（要么装了要么没装），
// 每次点击都打一次接口纯属浪费。
let capabilityCache: Capability[] | null = null
let capabilityInFlight: Promise<Capability[] | null> | null = null

async function loadCapabilities(): Promise<Capability[] | null> {
  if (capabilityCache) return capabilityCache
  if (capabilityInFlight) return capabilityInFlight
  capabilityInFlight = apiCall('get_capabilities_api_system_capabilities_get', {})
    .then((res) => {
      const caps = ((res as { capabilities?: Capability[] })?.capabilities || []) as Capability[]
      capabilityCache = caps
      return caps
    })
    .catch(() => null) // 探测失败不能挡住用户操作，下面按"未知"处理
    .finally(() => {
      capabilityInFlight = null
    })
  return capabilityInFlight
}

function showTranscribeUnavailable(cap: Capability) {
  // 用 ElMessageBox 而不是轻提示：这是一条**需要用户读完并做决定**的说明，
  // 一闪而过的 toast 会被忽略，用户随后又点一次，循环往复。
  //
  // 文案分层：user_message 是给普通用户的人话（"本机缺少…"），detail/fix 是
  // 给运维的技术细节（uv.lock / 镜像）。给桌面用户看后者等于没说。
  const headline = cap.user_message || '当前环境缺少语音转写所需的组件，暂时无法转录。'
  const technical = [cap.detail, cap.fix].filter(Boolean).join('　·　')
  const html = `
    <div style="line-height:1.8">
      <p style="margin:0 0 12px;font-size:15px">
        <b>${headline}</b>
      </p>
      <p style="margin:0 0 12px;background:#fff7e6;border-left:3px solid #e6a23c;
                padding:10px 12px;border-radius:4px">
        这台机器缺少语音转写所需的组件，所以这个功能暂时用不了。
        这不影响下载、速览和爆款拆解。
      </p>
      <p style="margin:0 0 8px;color:#5a5f6a">
        补装之后回到本页重新点「转录」即可，不需要重启平台。
      </p>
      ${technical ? `<p style="margin:0;color:#9aa0aa;font-size:12px">技术信息：${technical}</p>` : ''}
    </div>
  `
  ElMessageBox.alert(html, '暂时无法转录', {
    dangerouslyUseHTMLString: true,
    confirmButtonText: '我知道了',
    type: 'warning',
  }).catch(() => {})
}

/** 转录前的能力闸门。返回 true 表示可以继续入队。 */
async function ensureTranscribeReady(): Promise<boolean> {
  const caps = await loadCapabilities()
  if (!caps) {
    // 探测接口都拿不到（后端异常/网络问题）：不能装作没事，也不能误报"缺组件"。
    ElMessageBox.alert(
      '暂时无法确认这台机器能否转录（能力探测没有返回结果）。请刷新页面重试；'
        + '如果反复出现，请查看数据目录 logs 里的 api.log。',
      '无法开始转录',
      { confirmButtonText: '我知道了', type: 'warning' },
    ).catch(() => {})
    return false
  }
  const cap = caps.find((c) => c.key === 'transcription')
  if (!cap) return true // 后端没报这项能力：按"不限制"处理，避免误挡
  if (cap.available) return true
  showTranscribeUnavailable(cap)
  return false
}

async function act(id: number, kind: keyof typeof ASSET_ACTIONS) {
  // 转录必须先过能力闸门：绝不允许"点了没反应/排进一个永远跑不了的任务"。
  if (kind === 'transcribe' && !(await ensureTranscribeReady())) return
  await apiCall(ASSET_ACTIONS[kind], { asset_id: id })
  ElMessage.success('已加入队列')
  await load()
}

async function refreshMetrics(id: number) {
  await apiCall('enqueue_refresh_metrics_api_assets__asset_id__refresh_metrics_post', { asset_id: id })
  ElMessage.success('已加入指标刷新队列')
  await load()
}

async function exportSel(format: string) {
  const ids = selected.value.map((a) => a.asset_id)
  const data = await apiCall('export_assets_api_assets_export_post', {}, {
    body: { asset_ids: ids, format },
  })
  const content = Array.isArray(data)
    ? JSON.stringify(data, null, 2)
    : ((data as { content?: string }).content || '')
  const blob = new Blob([content], { type: 'text/plain' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `assets.${format}`
  a.click()
  URL.revokeObjectURL(url)
}

// 读取路由 query 里的筛选（从总览跳转过来时带 platform / account_id）。
// 抽成函数：首屏与 keep-alive 复用（onActivated）都要用；否则组件被缓存后
// 再次带 query 进入，老实例不会重新读参数，筛选会失灵。
// 用「路由签名」而非本地 filters 判断是否需要重查——页内手动改的筛选不该被当成路由变化。
let appliedQueryKey = ''
function routeQueryKey() {
  return `${route.query.platform || ''}|${route.query.account_id || ''}|${route.query.category || ''}`
}
function applyRouteQuery() {
  const qPlatform = String(route.query.platform || '')
  const qAccount = Number(route.query.account_id || 0)
  const qCategory = String(route.query.category || '')
  // Navigation without query (e.g. clicking the sidebar item) means "all
  // assets".  Only page-local filter edits are preserved; previously applied
  // route filters must be cleared or the empty list is unexplainable.
  filters.platform = qPlatform
  filters.account_id = qAccount || null
  filters.category = qCategory
  // A new route signature starts a new result set, including its total.
  page.value = 1
}

onMounted(() => {
  applyRouteQuery()
  appliedQueryKey = routeQueryKey()
  loadAccounts()
  loadTaxonomy()
  load()
})

// Changing only the hash query (e.g. overview -> /assets?platform=..., then
// sidebar -> /assets) keeps the same component instance, so neither onMounted
// nor onActivated fires. Apply route filters from the watcher instead.
watch(
  () => routeQueryKey(),
  (key) => {
    if (key === appliedQueryKey) return
    appliedQueryKey = key
    applyRouteQuery()
    load()
  },
)

let firstActivate = true
onActivated(() => {
  // onActivated 首次挂载也会触发；首屏由 onMounted 负责，跳过首次避免重复请求。
  if (firstActivate) {
    firstActivate = false
    return
  }
  // 复用缓存实例时**不重新拉取**：保留已加载内容，切页返回零加载、零跳变。
  // 只有从总览带筛选条件跳转进来（路由 query 变了）才按新条件重查。
  if (routeQueryKey() !== appliedQueryKey) {
    appliedQueryKey = routeQueryKey()
    applyRouteQuery()
    load()
  }
})

onDeactivated(() => {
  // 离开页面即停轮询、关详情抽屉，避免后台空转与"返回后仍停在旧详情"的割裂感。
  stopProcPoll()
  stopBdPoll()
  drawer.value = false
})

onUnmounted(() => {
  stopProcPoll()
  stopBdPoll()
})
</script>

<style scoped>
.ui-page { display: flex; flex-direction: column; gap: var(--sp-5); }
.ui-filters { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.ui-filters .grow { margin-left: auto; }

/* 素材卡片网格 */
/* 列宽下限 300px：保证四个操作按钮单行放下，卡片仍够紧凑 */
.asset-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: var(--sp-3); }
.asset {
  background: var(--surface);
  border: 1px solid var(--ink);
  box-shadow: var(--shadow-1);
  display: flex;
  flex-direction: column;
  transition: transform .14s ease-out, box-shadow .14s ease-out;
}
.asset:hover { box-shadow: var(--shadow-2); }
.asset.picked { outline: 3px solid var(--accent); outline-offset: -3px; }

.asset .cover {
  position: relative;
  aspect-ratio: 16 / 9;
  overflow: hidden;
  display: grid;
  place-items: center;
  background-color: var(--surface-3);
  background-size: cover;
  background-position: center;
  border-bottom: 1px solid var(--ink);
}
/* 无封面占位：图标 + 类型，避免整块空地 */
.asset .cover .ph {
  display: flex; flex-direction: column; align-items: center; gap: 6px;
  color: var(--muted);
}
.asset .cover .ph .ph-ic { font-size: var(--fs-3xl); line-height: 1; opacity: .5; }
.asset .cover .ph .ph-t { font-size: var(--fs-sm); font-weight: 700; letter-spacing: .14em; }
.asset .cover > img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.asset .cover .badge-plat,
.asset .cover .badge-type,
.asset .cover .badge-dur,
.asset .cover .badge-nofile {
  position: absolute;
  font-size: var(--fs-xs);
  font-weight: 600;
  padding: 2px 7px;
  border: 1px solid var(--ink);
  background: var(--surface);
  color: var(--ink);
}
.asset .cover .badge-plat { top: 6px; left: 6px; background: none; border: 0; padding: 0; }
.asset .cover .badge-type { top: 8px; right: 8px; background: var(--accent); color: var(--accent-ink); border-color: var(--accent); }
.asset .cover .badge-dur { bottom: 8px; right: 8px; font-variant-numeric: tabular-nums; }
.asset .cover .badge-nofile { bottom: 8px; right: 8px; color: var(--muted); }
/* 封面即入口：整块可点，hover 时浮出「播放 / 阅读」提示 */
.asset .cover.clickable { cursor: pointer; }
.asset .cover.clickable > img { transition: transform .18s ease-out, filter .18s ease-out; }
.asset .cover.clickable:hover > img { transform: scale(1.04); filter: brightness(.82); }
.asset .cover .cover-cta {
  position: absolute; inset: 0;
  display: flex; align-items: center; justify-content: center; gap: 8px;
  font-size: var(--fs-lg); font-weight: 750; color: #fff;
  text-shadow: 0 1px 6px rgba(0,0,0,.6);
  opacity: 0; transition: opacity .16s ease-out;
  pointer-events: none;
}
.asset .cover.clickable:hover .cover-cta { opacity: 1; }
.asset .cover .cover-cta .cta-ic {
  display: grid; place-items: center;
  width: 48px; height: 48px; border-radius: 50%;
  border: 2px solid #fff; background: rgba(0,0,0,.28);
  font-size: 20px;
}
.asset .body { padding: 13px 15px 15px; display: flex; flex-direction: column; gap: 9px; min-width: 0; flex: 1; }
.asset .title-row { display: flex; align-items: flex-start; gap: 8px; }
.asset .type-tag {
  flex: none; margin-top: 1px;
  font-size: var(--fs-xs); font-weight: 700;
  padding: 1px 6px; border: 1px solid var(--ink);
  background: var(--surface-2); color: var(--ink-2);
}
.asset .title {
  font-weight: 650; font-size: var(--fs-md); color: var(--ink); line-height: 1.35;
  display: -webkit-box; -webkit-line-clamp: 2; line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
  min-width: 0;
}
.asset .author { display: flex; align-items: center; gap: 7px; min-width: 0; }
.asset .ava {
  width: 22px; height: 22px; flex: none;
  background-color: var(--surface-2); background-size: cover; background-position: center;
  border: 1px solid var(--ink);
  display: grid; place-items: center;
  font-size: var(--fs-xs); font-weight: 700; color: var(--ink-2);
  overflow: hidden;
}
.asset .aname {
  color: var(--ink-2); font-size: var(--fs-sm); text-decoration: none;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.asset .aname:hover { color: var(--accent); text-decoration: underline; }
.asset .cat-inline { margin-left: auto; flex: none; }

.asset .meta-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 3px 12px; }
.asset .mrow { display: flex; align-items: center; gap: 6px; font-size: var(--fs-xs); min-width: 0; }
.asset .mk { color: var(--muted); min-width: 26px; flex: none; }
.asset .mv { color: var(--ink-2); font-variant-numeric: tabular-nums; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.asset .nums-inline { display: flex; gap: 8px; }
.asset .nums-inline b { color: var(--ink); font-weight: 650; }
.ui-badge.none { border-style: dashed; color: var(--muted); background: transparent; }
.ui-badge em { font-style: normal; opacity: .75; }

.asset .nums {
  display: flex; flex-wrap: wrap; gap: 4px 10px;
  font-size: var(--fs-xs); color: var(--muted);
  border-top: 1px dashed var(--line-soft);
  padding-top: 8px;
}
.asset .nums b { color: var(--ink); font-variant-numeric: tabular-nums; }

.asset .foot { display: flex; align-items: center; gap: 8px; font-size: var(--fs-xs); color: var(--muted); margin-top: 2px; }
.asset .foot .grow { margin-left: auto; }
.asset .stagers { display: flex; gap: 5px; flex-wrap: wrap; }
.asset .stagers .ui-badge { font-size: 10px; padding: 1px 6px; }
/* 窄屏：单列 */
@media (max-width: 640px) {
  .asset-grid { grid-template-columns: 1fr; }
}
.asset .pick input { width: 16px; height: 16px; accent-color: var(--accent); cursor: pointer; }

/* 操作区贴底：卡片同排等高时，按钮始终落在卡片下沿，不留空白 */
.asset .acts {
  display: flex; flex-wrap: wrap; gap: 6px;
  margin-top: auto; padding-top: 8px;
  border-top: 1px solid var(--line-soft);
}

/* ---------- 素材详情抽屉（横向 tab 布局） ---------- */
.dt { display: flex; flex-direction: column; gap: 14px; }
.dt-head { border-bottom: 2px solid var(--ink); padding-bottom: 10px; }
.dt-title { margin: 0 0 6px; font-size: 17px; line-height: 1.4; }
.dt-sub { margin: 0; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; color: var(--muted); font-size: var(--fs-sm); }

/* 分档加工置顶块 */
.dt-block { border: 1px solid var(--ink); background: var(--surface-2); padding: 10px 12px; }
.dt-pin { box-shadow: var(--shadow-1); }
.dt-block-title { font-weight: 700; font-size: var(--fs-md); margin-right: 4px; }
.wf-steps { display: flex; flex-wrap: wrap; gap: 6px; margin: 9px 0 2px; }
.wf-step {
  display: inline-flex; align-items: center; gap: 5px; min-height: 24px;
  padding: 2px 7px; border: 1px solid var(--line-soft); background: var(--surface);
  font-size: var(--fs-xs); color: var(--ink-2);
}
.wf-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--muted); flex: none; }
.wf-step.ok .wf-dot { background: var(--ok, #2f8f5b); }
.wf-step.bad .wf-dot { background: var(--danger, #b83b3b); }
.wf-step.run .wf-dot, .wf-step.warn .wf-dot { background: var(--accent); }
.wf-step.wait, .wf-step.mute { color: var(--muted); }
/* 跳过与外派：中性色实心点，告诉眼睛「这格定了，不是还在转」。
   空心点是「等待前置」专用，别混用。 */
.wf-step.mute .wf-dot { background: var(--surface-3); box-shadow: inset 0 0 0 1px var(--muted); }
.wf-step.mute { background: var(--surface-2); border-style: dashed; }
.wf-name { font-weight: 600; color: var(--ink); }
.wf-state { color: var(--muted); }
.wf-blocked { color: var(--muted); border-left: 1px solid var(--line-soft); padding-left: 5px; }
/* 跳过原因里的行动入口：跳过是「你还没做某事」，所以给一条能直接走的路。 */
.wf-fix { color: var(--accent); text-decoration: none; border-bottom: 1px solid currentColor; }
.wf-fix:hover { color: var(--ink); }
@media (max-width: 640px) {
  .wf-step { width: 100%; }
  .wf-blocked { margin-left: auto; }
  .moment-row { flex-wrap: wrap; }
  .moment-drivers { width: 100%; }
}

/* 横向 tab 栏 */
.dt-tabs { display: flex; gap: 0; border-bottom: 2px solid var(--ink); overflow-x: auto; }
.dt-tab {
  appearance: none; background: none; border: 0; cursor: pointer;
  font-family: inherit; font-size: var(--fs-md); color: var(--muted);
  padding: 9px 14px; white-space: nowrap;
  border-bottom: 3px solid transparent; margin-bottom: -2px;
  transition: color .15s ease-out, border-color .15s ease-out;
}
.dt-tab:hover { color: var(--ink); }
.dt-tab.on { color: var(--ink); font-weight: 700; border-bottom-color: var(--accent); }
.dt-tab-n {
  margin-left: 6px; font-size: 10px; padding: 0 5px;
  border: 1px solid var(--line-soft); color: var(--ink-2);
}
.dt-pane { padding-top: 6px; min-height: 120px; }
/* 区分「分析速览」与「爆款拆解·深度」：面板顶部一句话说明，避免用户混淆两个能力 */
.vision-hint {
  border-left: 3px solid var(--accent);
  padding: 8px 10px;
  background: var(--surface-2);
}
.vision-hint a { color: var(--accent); margin-left: 6px; text-decoration: none; }
.vision-hint a:hover { text-decoration: underline; }
.dt-hint {
  margin: 6px 0 12px; padding: 9px 12px;
  background: var(--surface-2); border-left: 3px solid var(--accent);
  font-size: var(--fs-sm); color: var(--ink-2); line-height: 1.6;
}
.dt-field { display: flex; gap: 12px; padding: 8px 0; border-bottom: 1px solid var(--line-soft); }
.dt-k { flex: none; width: 72px; color: var(--muted); font-size: var(--fs-sm); }
.dt-dir {
  flex: 1; min-width: 0; font-family: var(--font-mono); font-size: var(--fs-sm);
  word-break: break-all; color: var(--ink-2);
}
.dt-v { flex: 1; min-width: 0; word-break: break-all; font-size: var(--fs-sm); color: var(--ink-2); }
.dt-actions { margin-top: 14px; }
.dt-tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }

/* 播放器 / 文章阅读：弹层外观在 ui.css 统一定义，本页只加 .wide 变体 */
.player-wrap { background: oklch(0.12 0 0); display: grid; place-items: center; }
.player-wrap video { width: 100%; max-height: 64vh; display: block; }
.player-meta { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding: var(--sp-3) var(--sp-4); font-size: var(--fs-sm); color: var(--muted); }
.article-body { padding: var(--sp-5); overflow: auto; }
.art-meta { color: var(--muted); font-size: var(--fs-sm); margin: 0 0 14px; }
.art-html { line-height: 1.8; font-size: var(--fs-base); color: var(--ink-2); }
.art-html :deep(img) { max-width: 100%; height: auto; border: 1px solid var(--line-soft); }
.art-html :deep(p) { margin: 0 0 12px; }
.art-text { white-space: pre-wrap; font-family: var(--font-sans); line-height: 1.8; color: var(--ink-2); margin: 0; }

.filters { display: flex; gap: 8px; flex-wrap: wrap; }
.meta { color: #909399; margin: 4px 0 12px; }
.hint { color: #909399; font-size: 12px; margin: 8px 0 0; }
.comment { padding: 8px 0; border-bottom: 1px solid #f0f0f0; }
.c-head { display: flex; justify-content: space-between; }
.c-meta { color: #909399; font-size: 12px; }
.c-body { margin-top: 4px; font-size: 13px; }
.comment-total { color: #606266; font-size: 12px; margin: 0 0 4px; }
.comment-hint { color: #909399; font-size: 12px; }
.tier-row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.tier-actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 10px 0; }
.understand {
  background: var(--surface-2); border: 1px solid var(--line-soft);
  padding: 12px 14px; font-size: var(--fs-md); color: var(--ink-2);
}
.understand p { margin: 4px 0; }
/* 证据类别：不是装饰标签，是「这条素材该从哪找爆点」的结论，用色区分三类 */
.ev-pill {
  display: inline-flex; align-items: center; margin-left: 8px;
  padding: 1px 7px; border: 1px solid var(--line); background: var(--surface);
  font-size: var(--fs-xs); color: var(--ink-2);
}
.ev-pill.ev-words { border-color: color-mix(in oklab, var(--accent-2) 45%, var(--line)); color: var(--accent-2); }
.ev-pill.ev-reaction { border-color: color-mix(in oklab, var(--warn) 65%, var(--line)); color: color-mix(in oklab, var(--warn) 55%, var(--ink)); }
.ev-pill.ev-visual { border-color: color-mix(in oklab, var(--accent) 45%, var(--line)); color: var(--accent); }

/* 候选片段：时间 + 强度条 + 依据 */
.moment-block, .signal-block { margin: 14px 0 6px; }
.moment-head { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; margin-bottom: 8px; }
.moment-head b { font-size: var(--fs-md); color: var(--ink); }
.moment-list { display: flex; flex-direction: column; gap: 5px; }
.moment-row { display: flex; align-items: center; gap: 9px; font-size: var(--fs-sm); }
.moment-time {
  flex: none; min-width: 92px; font-family: var(--font-mono);
  font-variant-numeric: tabular-nums; color: var(--ink);
}
.moment-bar {
  flex: 1 1 120px; height: 9px; min-width: 60px;
  background: var(--surface-3); border: 1px solid var(--line-soft); overflow: hidden;
}
.moment-bar-fill { display: block; height: 100%; background: var(--accent); }
.moment-score {
  flex: none; min-width: 38px; text-align: right;
  font-family: var(--font-mono); font-variant-numeric: tabular-nums; color: var(--muted);
}
.moment-drivers { flex: none; display: flex; gap: 4px; flex-wrap: wrap; }
.driver {
  padding: 0 5px; border: 1px solid var(--line-soft); background: var(--surface);
  font-size: var(--fs-xs); color: var(--ink-2); cursor: default;
}

/* 通篇信号：等宽格子拼成的时间带，每格是若干秒的峰值响度 */
.signal-strip {
  display: flex; gap: 1px; height: 46px; align-items: flex-end;
  border: 1px solid var(--line-soft); background: var(--surface); padding: 2px;
}
.signal-cell { flex: 1 1 0; min-width: 1px; display: block; }
.signal-legend { display: flex; align-items: center; gap: 6px; margin-top: 6px; font-size: var(--fs-xs); color: var(--muted); }
.legend-swatch { display: inline-block; width: 12px; height: 9px; border: 1px solid var(--line-soft); }
.signal-legend .grow { flex: 1; }
.dims { display: flex; flex-direction: column; gap: 4px; margin: 8px 0; }
.dim { display: flex; gap: 8px; }
.dim-k { color: #909399; min-width: 88px; }
.dim-v { flex: 1; }
.err { color: #f56c6c; font-size: 12px; }

/* 爆款拆解 */
.bd-actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }

/* 外部执行器的两种等待态。与 .dt-hint 的区分是有意的：hint 是「知会」，
   这两条是「当前正在发生什么」——用户在等一个不由平台控制的结果。 */
.bd-state {
  margin: 10px 0 0; padding: 10px 14px;
  border: 1px solid var(--line-soft);
  background: var(--surface-2);
  font-size: var(--fs-sm); color: var(--ink-2); line-height: 1.7;
  max-width: 76ch;
}
.bd-state b { font-family: var(--font-mono); font-weight: 700; color: var(--ink); }
.bd-state a { color: var(--accent); }
.bd-state-claim {
  border-color: var(--accent-line);
  background: var(--accent-soft);
}

.bd-report { margin-top: 12px; }
/* 产出方标签：三条路径（平台 / 兜底 / 外部）用颜色区分，扫一眼就能看出
   这份报告是谁做的，不必去读 model 字符串。 */
.producer {
  font-family: var(--font-mono); font-weight: 700;
  padding: 1px 6px; border: 1px solid var(--line-soft); background: var(--surface-2);
}
.producer.ext { color: var(--accent); border-color: var(--accent-line); background: var(--accent-soft); }
.producer.fb { color: var(--ink); border-color: var(--ink); background: var(--surface); }
.bd-head { display: flex; gap: 16px; align-items: center; }
.bd-verdict { flex: 1; }
.bd-verdict-text { font-size: 15px; font-weight: 600; margin: 0 0 6px; }
.bd-block { margin-top: 14px; }
.bd-block h4 { margin: 0 0 6px; font-size: 13px; color: #303133; }
.bd-block p { margin: 4px 0; font-size: 13px; }
.bd-metrics { display: grid; grid-template-columns: repeat(2, 1fr); gap: 4px 16px; font-size: 13px; }
.bd-metric { display: flex; gap: 8px; }
.metric-unknown { display: inline-flex; align-items: center; gap: 4px; color: var(--muted); }
.ui-link-btn { border: 0; background: none; padding: 0; font: inherit; color: var(--accent); cursor: pointer; }
.ui-link-btn:hover { text-decoration: underline; text-underline-offset: 2px; }
.bd-list { margin: 4px 0; padding-left: 20px; font-size: 13px; }
.bd-list li { margin: 2px 0; }
.hm-list { display: flex; flex-direction: column; gap: 6px; }
.hm-row {
  display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap;
  padding: 6px 9px; border: 1px solid var(--line-soft); background: var(--surface-2);
  font-size: var(--fs-sm);
}
.hm-name { flex: none; font-weight: 700; color: var(--accent); }
.hm-seg {
  flex: none; padding: 0 5px; border: 1px solid var(--line-soft); background: var(--surface);
  font-family: var(--font-mono); font-size: var(--fs-xs); color: var(--muted);
}
.hm-evidence { flex: 1 1 200px; min-width: 0; color: var(--ink-2); }
</style>
