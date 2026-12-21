<template>
  <div class="ui-page">
    <div class="ui-head">
      <h1>AI 接入</h1>
      <span class="sub">API Key、MCP 与 Skill 能力开放</span>
    </div>

    <div class="ui-tabs">
      <button class="ui-tab" :class="{ on: tab === 'keys' }" @click="tab = 'keys'">API Key</button>
      <button class="ui-tab" :class="{ on: tab === 'mcp' }" @click="tab = 'mcp'">MCP 接入</button>
      <button class="ui-tab" :class="{ on: tab === 'logs' }" @click="switchLogs">调用日志</button>
    </div>

    <!-- API Key 管理 -->
    <template v-if="tab === 'keys'">
      <div class="bar">
        <button class="ui-btn primary" @click="openKey(false)">创建 Key</button>
        <button v-if="scopeOptions.knowledge" class="ui-btn" @click="openKey(true)">连接知识库</button>
        <span class="grow" />
        <span class="ui-badge">共 {{ keys.length }}</span>
        <span class="ui-badge ok">启用 {{ keys.filter((k) => k.enabled).length }}</span>
      </div>
      <section class="ui-panel" v-loading="loading">
        <div v-if="!loading && !keys.length" class="ui-empty">
          <div class="big">还没有 API Key</div>
          <p>创建一个 Key，第三方智能体就能通过 /api/* 调用平台能力。</p>
        </div>
        <div v-else class="ui-table-scroll">
        <table class="ui-table">
          <thead>
            <tr>
              <th>名称</th><th style="width: 130px">前缀</th><th>权限</th>
              <th style="width: 100px; text-align: right">限流/分</th>
              <th style="width: 90px">状态</th>
              <th style="width: 90px; text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in keys" :key="row.id">
              <td class="strong">{{ row.name }}
                <button v-if="row.scopes.includes('knowledge')" class="ui-btn ghost sm" @click="openHistory(row)">导出记录</button>
              </td>
              <td class="num">{{ row.prefix }}</td>
              <td>
                <span v-for="s in row.scopes" :key="s" class="ui-badge acc" style="margin-right: 4px">{{ s }}</span>
              </td>
              <td class="num">{{ row.rate_limit_per_min }}</td>
              <td>
                <span class="ui-badge" :class="{ ok: row.enabled }">{{ row.enabled ? '启用' : '已吊销' }}</span>
              </td>
              <td style="text-align: right">
                <button class="ui-btn ghost sm danger" :disabled="!row.enabled || revoking" :aria-busy="revoking" @click="confirmRevoke(row)">吊销</button>
              </td>
            </tr>
          </tbody>
        </table>
        </div>
      </section>
    </template>

    <!-- MCP 接入 -->
    <template v-else-if="tab === 'mcp'">
      <section class="ui-panel">
        <div class="ui-panel-head">
          <h2>3 步接入你的 AI 助手</h2>
          <span class="hint">不用懂代码。建好 Key，把提示词交给 Agent，它会自己装好并验证</span>
        </div>
        <div class="ui-panel-body quick-steps">
          <div class="quick-step" :class="{ done: !!keys.length }">
            <span class="qs-num">1</span>
            <div><b>创建 API Key</b><small>{{ keys.length ? `已创建 ${keys.length} 个` : '回到「API Key」页创建' }}</small></div>
          </div>
          <div class="quick-step" :class="{ done: !!mcpKey.trim() }">
            <span class="qs-num">2</span>
            <div><b>填写平台信息</b><small>{{ mcpKey.trim() ? '信息已就绪，可以复制提示词' : '在下方向导填写 Key 与地址' }}</small></div>
          </div>
          <div class="quick-step">
            <span class="qs-num">3</span>
            <div><b>交给 Agent 执行</b><small>复制提示词，粘贴给 Codex / Claude Code</small></div>
          </div>
        </div>
      </section>

      <section class="ui-panel executor-strip">
        <div class="ui-panel-head">
          <h2>两道工序由谁执行</h2>
          <span class="hint">在「设置」里分别切换，互不影响</span>
        </div>
        <div class="ui-panel-body">
          <p class="executor-line">
            <span class="executor-label">爆款拆解</span>
            <span class="ui-badge" :class="executorIsExternal ? 'acc' : 'ok'">
              {{ executorIsExternal ? '外部 Agent' : '平台自己' }}
            </span>
            <span v-if="executorIsExternal">
              素材排队等 Agent 认领。认领后 <b>{{ manifest.settings.claim_lease_min }} 分钟</b>内没回传算失联，
              可被接管；连续 <b>{{ manifest.settings.max_attempts }} 次</b>无人回传
              <template v-if="manifest.settings.internal_fallback">后由平台兜底补跑一次。</template>
              <template v-else>后落成一条可见的失败记录（兜底已关闭）。</template>
            </span>
            <span v-else>平台调用自己的模型完成，外部 Agent 仍可读料包，但无法回传报告覆盖结果。</span>
          </p>
          <p class="executor-line">
            <span class="executor-label">视频理解</span>
            <span class="ui-badge" :class="understandState.cls">{{ understandState.label }}</span>
            <span v-if="understandState.label === '关闭'">
              这一步不运行，也不会外派给任何 Agent。下游拆解会一并跳过并注明原因。
            </span>
            <span v-else-if="understandIsExternal">
              料包里带 <b>15 分钟有效</b>的视频下载链接，Agent 自己拉片。认领后
              <b>{{ understandSettings.claim_lease_min }} 分钟</b>内没回传算失联；连续
              <b>{{ understandSettings.max_attempts }} 次</b>无人回传
              <template v-if="understandSettings.internal_fallback">后由平台兜底补跑（兜底会重新压一遍视频，较慢）。</template>
              <template v-else>后落成一条可见的失败记录（兜底已关闭）。</template>
            </span>
            <span v-else>
              平台调用自己的视觉模型。只配了「视频理解」没配「封面判类」时会直接跳过，
              不再记成运行故障。
            </span>
          </p>
        </div>
      </section>

      <section class="ui-panel">
        <div class="ui-panel-head">
          <h2>接入向导</h2>
          <span class="hint">{{ missingProjectDir && mcpMode === 'stdio' ? '填写代码目录后，下面的提示词就是完整可执行指令' : '下面的提示词就是完整可执行指令' }}</span>
          <div class="grow" />
          <div class="ui-seg" role="group" aria-label="接入方式">
            <button :class="{ on: mcpMode === 'stdio' }" @click="pickMode('stdio')">本机进程</button>
            <button :class="{ on: mcpMode === 'remote' }" @click="pickMode('remote')">远程 URL</button>
          </div>
        </div>
        <div class="ui-panel-body guide-form">
          <label v-if="mcpMode === 'remote'" class="gfield">
            <span>MCP 端点地址</span>
            <!-- 绑生效值而不是原始 ref：框里必须显示真正会写进配置的地址，
                 显示空框会让用户以为没配好，而生成的配置里其实已有地址。 -->
            <el-input
              :model-value="effectiveRemoteUrl"
              placeholder="http://10.0.0.23:9100/mcp"
              @update:model-value="(v: string) => (mcpRemoteUrl = v)"
            >
              <template #append>
                <button class="ui-btn sm" @click="mcpRemoteUrl = ''">用当前地址</button>
              </template>
            </el-input>
            <small>客户端只填这个地址和 Key，不用装源码。Agent 在别的机器时填局域网地址。</small>
          </label>
          <label v-else class="gfield">
            <span>平台地址</span>
            <el-input v-model="mcpBase" placeholder="http://10.0.0.23:9100">
              <template #append>
                <button class="ui-btn sm" @click="mcpBase = backendOrigin()">用当前地址</button>
              </template>
            </el-input>
            <small>Agent 与平台不在同一台机器时，填局域网 / Tailscale 地址，不要填 localhost。</small>
          </label>
          <label class="gfield">
            <span>API Key</span>
            <el-input v-model="mcpKey" type="password" show-password placeholder="sk-...（创建后只显示一次）" />
            <small>在「API Key」页创建后复制到此处。平台只存哈希，丢了只能重建。</small>
          </label>
          <label v-if="mcpMode === 'stdio'" class="gfield">
            <span>platform-api 目录</span>
            <el-input v-model="mcpProjectDir" placeholder="填写部署 platform-api 代码的绝对路径" />
            <small>Agent 会在这个目录执行 <code>uv sync --extra mcp</code> 并启动 MCP。</small>
          </label>
          <p v-else-if="!remoteEnabled" class="gfield-note">
            <span class="ui-badge warn">端点未启用</span>
            服务端开关没开，这个地址现在访问不到。填好
            <code>PLATFORM_MCP_REMOTE_ENABLED=true</code> 与
            <code>PLATFORM_MCP_ALLOWED_HOSTS</code> 后重启服务，再复制提示词。
          </p>
        </div>
      </section>

      <section class="ui-panel prompt-panel">
        <div class="ui-panel-head">
          <h2>一键接入提示词</h2>
          <span class="hint">复制整段，粘贴给 Codex / Claude Code / Cursor 里的 Agent</span>
          <div class="grow" />
          <button class="ui-btn primary sm" :disabled="copying" :aria-busy="copying" @click="copyAgentPrompt">{{ copying ? '复制中…' : '复制给 Agent' }}</button>
        </div>
        <div class="ui-panel-body">
          <pre class="code prompt-code">{{ agentPrompt }}</pre>
          <p class="hint" style="display:block;margin-top:10px">
            <template v-if="mcpMode === 'remote'">
              Agent 会完成：写客户端 URL 配置 → 调一个查询工具验证连通。不需要装依赖、不需要源码目录。
            </template>
            <template v-else>
              Agent 会完成：安装 MCP → 自检 → 写客户端配置 → 调一个查询工具验证连通。
            </template>
            提示词含完整 Key，只在本地 / 私人 Agent 会话里粘贴，不要发到公开群聊或网页。
          </p>
        </div>
      </section>

      <section class="ui-panel">
        <div class="ui-panel-head">
          <h2>或者：手动配置</h2>
          <span class="hint">Agent 不方便执行终端命令时，用下面的配置自己贴</span>
          <div class="grow" />
          <button class="ui-btn sm" :disabled="copying" :aria-busy="copying" @click="copyMcp">{{ copying ? '复制中…' : '复制 Codex 配置' }}</button>
        </div>
        <div class="ui-panel-body">
          <template v-if="mcpMode === 'remote'">
            <ol class="steps">
              <li>不用装任何东西：MCP 由平台自己跑，客户端只填 URL 和 Key。</li>
              <li>把下面配置贴进客户端，重启后用 <code>/mcp</code> 确认能看到 <code>xsai-platform</code>。</li>
              <li>连不上先看返回码：<code>421</code> = Host 白名单没写这个地址，<code>404</code> = 服务端开关没开。</li>
            </ol>
            <p class="hint" style="display:block;margin:10px 0 6px">Codex · 追加到 <code>~/.codex/config.toml</code></p>
            <pre class="code">{{ mcpRemoteConfig }}</pre>
            <p class="hint" style="display:block;margin:14px 0 6px">Claude Code · 命令行执行一条</p>
            <pre class="code">{{ claudeRemoteCmd }}</pre>
            <p class="hint" style="display:block;margin:14px 0 0">
              远程通道默认<b>只能查询</b>：建任务、扫码登录这类写操作要在服务端打开
              <code>PLATFORM_MCP_REMOTE_ALLOW_OPERATE</code>。想从公网访问（域名 / 内网穿透）见
              <code>docs/mcp-public-deployment.md</code>。
            </p>
          </template>
          <template v-else>
            <ol class="steps">
              <li>装依赖：<code>cd {{ mcpProjectDir }} &amp;&amp; uv sync --extra mcp</code></li>
              <li>自检：<code>PLATFORM_API_BASE={{ apiBase }} PLATFORM_API_KEY={{ mcpKeyPreview }} uv run python -m mcp_server.server --self-check</code></li>
              <li>把下面配置贴进客户端，重启后用 <code>/mcp</code> 确认能看到 <code>xsai-platform</code>。</li>
            </ol>
            <p class="hint" style="display:block;margin:10px 0 6px">Codex · 追加到 <code>~/.codex/config.toml</code></p>
            <pre class="code">{{ mcpConfig }}</pre>
            <p class="hint" style="display:block;margin:14px 0 6px">Claude Code · 命令行执行一条</p>
            <pre class="code">{{ claudeCmd }}</pre>
            <p class="hint" style="display:block;margin:14px 0 0">
              完整步骤见 <code>docs/mcp-integration.md</code>；排错先跑
              <code>uv run python -m mcp_server.server --self-check</code>。
            </p>
          </template>
        </div>
      </section>
      <section class="ui-panel">
        <div class="ui-panel-head">
          <h2>可用工具（{{ manifest.tool_count }}）</h2>
          <span class="hint">清单由后端 <code>/api/agent/manifest</code> 给出，工具按 Key 的权限范围放行</span>
        </div>
        <div class="ui-panel-body">
          <div v-if="manifestTools.length" class="tool-groups">
            <div v-for="group in toolGroups" :key="group.key" class="tool-group">
              <h3 class="tool-group-title">
                {{ group.title }}
                <span class="tool-group-count">{{ group.tools.length }}</span>
              </h3>
              <p class="tool-group-note">{{ group.note }}</p>
              <div class="tool-list">
                <div v-for="t in group.tools" :key="t.name" class="tool">
                  <code>{{ t.name }}</code>
                  <span>{{ t.summary }}</span>
                  <!-- 两个外移工位用同一种强调色：它们都是「要专门授权才能交作业」的
                       scope，用两种颜色反而让人以为风险不同。 -->
                  <span class="ui-badge" :class="{ acc: t.scope === 'breakdown' || t.scope === 'understand' }">{{ t.scope }}</span>
                </div>
              </div>
            </div>
          </div>
          <div v-else class="tool-fallback">
            <p>清单暂时读不到（后端未响应该接口）。工具以 <code>uv run python -m mcp_server.server --self-check</code> 的输出为准。</p>
          </div>

          <div v-if="manifest.resources.length" class="tool-group">
            <h3 class="tool-group-title">
              规则资源
              <span class="tool-group-count">{{ manifest.resources.length }}</span>
            </h3>
            <p class="tool-group-note">规则走 MCP resource 而不是工具：不占每一轮的上下文预算，Agent 需要时才读。</p>
            <div class="tool-list">
              <div v-for="r in manifest.resources" :key="r.uri" class="tool">
                <code>{{ r.uri }}</code>
                <span>{{ r.summary }}</span>
                <span class="ui-badge">resource</span>
              </div>
            </div>
          </div>
        </div>
      </section>
    </template>

    <!-- 调用日志：先让人看懂（谁 / 做了什么 / 结果 / 耗时），原始细节收进展开行 -->
    <template v-else>
      <div class="ui-bar log-filters">
        <button class="ui-btn" :disabled="loadingLogs" @click="loadLogs()">刷新</button>
        <el-select v-model="logStatus" clearable placeholder="全部结果" style="width: 130px" @change="applyLogFilters">
          <el-option label="成功" value="ok" />
          <el-option label="失败" value="error" />
          <el-option label="被拒绝" value="denied" />
        </el-select>
        <el-select v-model="logKey" clearable placeholder="全部 Key" style="width: 190px" @change="applyLogFilters">
          <el-option v-for="opt in logKeyOptions" :key="opt.value" :label="opt.label" :value="opt.value" />
        </el-select>
        <span class="grow" />
        <span class="ui-badge log-total">{{ logApprox ? `最近 ${logTotal} 条` : `共 ${logTotal} 条` }}</span>
      </div>
      <p class="log-lead">
        智能体每调用一次平台能力就会记一条：谁在调、做了什么、成功没有、花了多久。点一行可看工具标识和原始参数。
      </p>
      <section class="ui-panel" v-loading="loadingLogs">
        <div v-if="!loadingLogs && !logItems.length && !hasLogFilters" class="ui-empty">
          <div class="big">还没有调用记录</div>
          <p>外部智能体通过 API Key 调用之后，这里会留下记录：谁、做了什么、结果怎样。</p>
        </div>
        <div v-else-if="!loadingLogs && !logItems.length" class="ui-empty">
          <div class="big">没有符合筛选条件的记录</div>
          <p>换一个结果或 Key 试试，也可以清除筛选看全部。</p>
          <button class="ui-btn sm" @click="clearLogFilters">清除筛选</button>
        </div>
        <div v-else class="ui-table-scroll">
        <table class="ui-table log-table">
          <thead>
            <tr>
              <th style="width: 165px">时间</th>
              <th style="width: 150px">谁在调</th>
              <th>做了什么</th>
              <th style="width: 86px">结果</th>
              <th style="width: 100px; text-align: right">耗时</th>
              <th style="width: 78px; text-align: right">操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="row in logItems" :key="row.id">
              <tr class="clickable" @click="toggleLog(row.id)">
                <td class="mono log-time">{{ fmt(row.created_at) }}</td>
                <td class="strong who">{{ keyLabel(row) }}</td>
                <td>
                  <div class="strong">{{ actionLabel(row) }}</div>
                  <div v-if="paramsText(row)" class="dim">{{ paramsText(row) }}</div>
                </td>
                <td><span class="ui-badge" :class="statusClass(row.status)">{{ statusLabel(row.status) }}</span></td>
                <td class="num log-time">{{ formatDuration(row.duration_ms) }}</td>
                <td style="text-align: right">
                  <button class="ui-btn sm ghost" @click.stop="toggleLog(row.id)">{{ expandedLogs.has(row.id) ? '收起' : '详情' }}</button>
                </td>
              </tr>
              <tr v-if="expandedLogs.has(row.id)" class="detail-row">
                <td colspan="6">
                  <!-- 展开区只回答「这条到底是什么调用」。原始字段全列在这里，
                       不再挤在表格行里让普通人对着英文和 None 发呆。 -->
                  <div class="log-detail">
                    <p v-if="row.action_summary" class="log-summary">{{ row.action_summary }}</p>
                    <p v-if="statusNote(row.status)" class="log-note" :class="statusClass(row.status)">{{ statusNote(row.status) }}</p>
                    <dl class="log-facts">
                      <div><dt>工具标识</dt><dd class="mono">{{ row.tool }}</dd></div>
                      <div><dt>原始参数</dt><dd class="mono">{{ row.params_summary || '（无）' }}</dd></div>
                      <div><dt>调用方</dt><dd>{{ logCallerDetail(row) }}</dd></div>
                      <div><dt>耗时</dt><dd class="mono">{{ row.duration_ms ?? 0 }} 毫秒</dd></div>
                      <div><dt>记录编号</dt><dd class="mono">#{{ row.id }}</dd></div>
                    </dl>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
        </div>
      </section>
      <PagedBar
        :page="logPage"
        :page-size="logPageSize"
        :total="logTotal"
        :disabled="loadingLogs"
        @change="changeLogPage"
      />
    </template>

    <!-- 吊销确认 -->
    <div v-if="revokeTarget" class="ui-modal" @click.self="revokeTarget = null">
      <div class="ui-modal-box">
        <div class="ui-panel-head"><h2>吊销 API Key</h2></div>
        <div class="ui-modal-body">
          <p>确定吊销「{{ revokeTarget.name }}」？吊销后立即失效，使用它的调用会全部失败。</p>
        </div>
        <div class="ui-modal-foot">
          <button class="ui-btn" :disabled="revoking" @click="revokeTarget = null">取消</button>
          <button class="ui-btn danger" :disabled="revoking" :aria-busy="revoking" @click="doRevoke">{{ revoking ? '吊销中…' : '确认吊销' }}</button>
        </div>
      </div>
    </div>

    <el-dialog v-model="historyOpen" :title="historyKey?.name + ' · 导出记录'" width="min(92vw, 510px)">
      <div v-loading="checking">
        <p v-if="historyError" role="alert">{{ historyError }}</p>
        <p v-else-if="!checking && !history.length">过去 24 小时没有导出记录</p>
        <section v-for="batch in history" :key="batch.revision" class="export-history">
          <b>批次 #{{ batch.revision }} · {{ batch.failed ? '部分失败' : phaseNames[batch.status] || batch.status }}</b>
          <p>已检查 {{ batch.scanned }} · 变更 {{ batch.changed }} · 失败 {{ batch.failed }}</p>
          <div v-for="issue in batch.issues" :key="issue.item || issue.asset_id">
            <RouterLink :to="issue.view_path || { path: '/assets', query: { asset_id: issue.asset_id } }">
              {{ issue.item?.startsWith('distill') ? `蒸馏报告 ${issue.item}` : `资料 #${issue.asset_id}` }}
            </RouterLink>
            · {{ issue.message }}
          </div>
          <small v-if="batch.failed">最多显示 5 条。修正资料后，在接收端继续导入。</small>
        </section>
      </div>
      <template #footer>
        <el-button :loading="checking" @click="historyKey && openHistory(historyKey)">刷新最近 5 批</el-button>
      </template>
    </el-dialog>

    <!-- 创建 Key 弹窗 -->
    <el-dialog v-model="dialog" :title="knowledgeMode ? '连接知识库' : '创建 API Key'" width="min(92vw, 460px)">
      <el-form label-width="90px">
        <el-form-item label="名称">
          <el-input v-model="form.name" placeholder="例如：我的智能体" />
        </el-form-item>
        <el-form-item v-if="knowledgeMode" label="权限范围">
          只读导出全部素材的知识资料和最新指标，不能修改素材或运行采集任务。
        </el-form-item>
        <el-form-item v-if="knowledgeMode" label=" ">
          <small class="form-hint">
            装好星算桌面端后，直接点「用星算助手一键导入」：星采生成一次性授权码唤起桌面端，
            在桌面端确认一次，全部资料会以 Markdown 文件导入所选知识库并建立索引。
            <template v-if="!secureOrigin">
              当前页面地址不是 HTTPS，也不是本机回环或局域网私有地址，桌面端会拒绝连接；请改用 HTTPS 域名，或在本机/局域网私有地址打开。
            </template>
            <template v-else-if="lanPlainHttp">
              当前是局域网明文 HTTP：一次性授权码和只读密钥只在这次导入中经局域网传输，请只在可信网络里使用。
            </template>
          </small>
        </el-form-item>
        <el-form-item v-else label="权限范围">
          <!-- 选项来自 manifest.scopes：新增 scope 时这里自动跟上。
               曾经写死过一份，加了 understand 之后接口接受、界面却不显示，
               用户根本勾不到它。 -->
          <el-checkbox-group v-model="form.scopes">
            <el-checkbox v-for="(desc, name) in genericScopes" :key="name" :value="name">
              {{ name }}（{{ desc }}）
            </el-checkbox>
          </el-checkbox-group>
        </el-form-item>
        <el-form-item v-if="!knowledgeMode && needsUnderstandHint" label=" ">
          <small class="form-hint">
            要外派「视频理解」，需要勾上 <code>understand</code>；只勾 read 能看料但交不了作业。
          </small>
        </el-form-item>
        <el-form-item label="限流/分">
          <el-input-number v-model="form.rate_limit_per_min" :min="1" :max="6000" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="creating || pairing" @click="dialog = false">取消</el-button>
        <el-button v-if="knowledgeMode" :loading="creating" :disabled="creating || pairing" @click="create">仅创建密钥</el-button>
        <el-button
          v-if="knowledgeMode"
          type="primary"
          :loading="pairing"
          :disabled="creating || pairing || !secureOrigin"
          @click="pairWithDesktop"
        >用星算助手一键导入</el-button>
        <el-button v-else type="primary" :loading="creating" :disabled="creating" @click="create">创建</el-button>
      </template>
    </el-dialog>

    <!-- 一键导入：一次性授权码只放深链参数，长期密钥由星算本机换取并保存 -->
    <el-dialog v-model="pairOpen" title="用星算助手一键导入" width="min(92vw, 460px)" @closed="pairLink = ''">
      <p>已生成一次性授权码，正在唤起星算助手…</p>
      <p>
        在星算弹出的确认卡片里点「确认导入」后，星采的全部资料会渲染成 Markdown 文件，
        写到星算知识库的磁盘目录里，并自动登记文档、建立索引。
      </p>
      <p>
        <a :href="pairLink" rel="noopener" @click.prevent="launchPairLink">没有自动打开？点这里重新唤起星算助手</a>
      </p>
      <p class="hint">授权码 10 分钟内有效、只能使用一次。长期只读密钥只在星算本机生成并保存进系统钥匙串，星采不保存也不显示它。</p>
      <template #footer>
        <el-button @click="pairOpen = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 新 Key 明文展示（仅一次） -->
    <el-dialog v-model="showKey" title="请立即保存（只显示这一次）" width="min(92vw, 520px)" @closed="newKey = ''">
      <el-alert type="warning" :closable="false" title="关闭后无法再次查看此 Key 明文" style="margin-bottom: 12px" />
      <template v-if="knowledgeMode">
        <p>在目标知识库打开「导入资料 → 外部资料」，填写服务地址和下方密钥。</p>
        <p v-if="secureOrigin">服务地址 <code>{{ secureOrigin }}</code></p>
        <el-alert v-else type="warning" :closable="false" title="跨设备连接请使用受信任的 HTTPS 地址，或本机/局域网私有地址，当前地址不能直接连接。" />
        <p>知识导出密钥</p>
      </template>
      <el-input :model-value="newKey" readonly>
        <template #append>
          <el-button :loading="copying" :disabled="copying" @click="copyKey">复制</el-button>
        </template>
      </el-input>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { computed, onMounted, reactive, ref } from 'vue'
import { apiCall, apiCallWithMeta, apiErrorMessage } from '../api'
import { useAction } from '../composables/useAction'
import { useClipboard } from '../composables/useClipboard'
import { usePagedList } from '../composables/usePagedList'
import PagedBar from '../components/PagedBar.vue'
import type { ExportSummary, KeyCreate, ApiKeyOut, ApiCallLogOut, AgentManifestOut } from '../api.generated'
import {
  actionLabel,
  formatDuration,
  humanizeParams,
  keyLabel,
  statusClass,
  statusLabel,
  statusNote,
} from '../utils/callLog'
import { formatDateTime } from '../utils/time'
import { isPlainHttpOrigin, pairOrigin } from '../utils/pairOrigin'

const tab = ref('keys')
const keys = ref<ApiKeyOut[]>([])
const loading = ref(false)
const dialog = ref(false)
const showKey = ref(false)
const newKey = ref('')
const form = reactive<KeyCreate>({ name: '', scopes: ['read', 'operate'], rate_limit_per_min: 60 })

const knowledgeMode = ref(false)
const pairOpen = ref(false)
const pairLink = ref('')
function openKey(knowledge: boolean) {
  knowledgeMode.value = knowledge
  form.name = knowledge ? '知识库只读连接' : ''
  form.scopes = knowledge ? ['knowledge'] : ['read', 'operate']
  form.rate_limit_per_min = 60
  dialog.value = true
}

const secureOrigin = computed(() => pairOrigin(backendOrigin()))
const lanPlainHttp = computed(() => Boolean(secureOrigin.value) && isPlainHttpOrigin(secureOrigin.value))
const historyOpen = ref(false)
const historyKey = ref<ApiKeyOut>()
const history = ref<ExportSummary[]>([])
const checking = ref(false)
const historyError = ref('')
const phaseNames: Record<string,string> = { ready: '已备好', building: '准备中', failed: '导出失败' }
let historyRequest = 0
async function openHistory(row: ApiKeyOut) {
  const request = ++historyRequest
  historyKey.value = row
  history.value = []
  historyOpen.value = true
  checking.value = true
  historyError.value = ''
  try {
    const result = await apiCall('export_history_api_knowledge_history__key_id__get', { key_id: row.id }, { silent: true })
    if (request === historyRequest) history.value = result
  } catch (e) {
    if (request === historyRequest) historyError.value = apiErrorMessage(e, '读取失败，请刷新重试')
  } finally {
    if (request === historyRequest) checking.value = false
  }
}

// MCP 接入向导：用户只填三项，其余自动生成。
/** MCP 必须连后端而不是 Vite 页面：开发态 5173 自动换成同主机的 9100。 */
function backendOrigin() {
  try {
    const url = new URL(location.origin)
    if (url.port === '5173') url.port = '9100'
    return url.origin
  } catch {
    return location.origin
  }
}

const mcpBase = ref(backendOrigin())
const mcpKey = ref('')
const mcpProjectDir = ref('')

/**
 * 接入方式。远程模式是给 Docker / NAS 用户的：机器上没有源码，装不了 stdio 进程。
 * 两种模式生成的配置完全不同，共用一套表单会把两种用户都误导。
 */
const mcpMode = ref<'stdio' | 'remote'>('stdio')
/** 用户手动切过就不再替他自动选。 */
const modeTouched = ref(false)

function pickMode(mode: 'stdio' | 'remote') {
  mcpMode.value = mode
  modeTouched.value = true
}

/** 后端是否真的挂载了 /mcp。读自 manifest，不在前端猜。 */
const remoteEnabled = computed(() => manifest.value.remote?.enabled === true)
const remotePath = computed(() => String(manifest.value.remote?.path || '/mcp'))

/** 远程端点地址：主机取自「平台地址」，路径取自后端实际挂载点。 */
const defaultRemoteUrl = computed(() => {
  try {
    return new URL(remotePath.value, apiBase.value).toString()
  } catch {
    return `${apiBase.value}${remotePath.value}`
  }
})
const mcpRemoteUrl = ref('')

/** 用户没手改过就跟着「用当前地址」走，改过就尊重用户。 */
const effectiveRemoteUrl = computed(() => mcpRemoteUrl.value.trim() || defaultRemoteUrl.value)

function maskKey(value: string) {
  const key = (value || '').trim()
  if (!key) return 'sk-你的key'
  if (key.length <= 12) return key
  return `${key.slice(0, 8)}…${key.slice(-4)}`
}

const mcpKeyPreview = computed(() => maskKey(mcpKey.value))

// MCP 走本地 stdio 进程（不是 HTTP URL）：这里给出可直接粘贴的配置。
const apiBase = computed(() => mcpBase.value.trim() || backendOrigin())
const projectDir = computed(() => mcpProjectDir.value.trim())
const missingProjectDir = computed(() => !projectDir.value)
const mcpConfig = computed(
  () => missingProjectDir.value
    ? '请先填写 platform-api 代码目录，再生成 MCP 配置。'
    : `[mcp_servers.xsai-platform]
command = "uv"
args = ["run", "--project", "${projectDir.value}", "python", "-m", "mcp_server.server"]
cwd = "${projectDir.value}"

[mcp_servers.xsai-platform.env]
PLATFORM_API_BASE = "${apiBase.value}"
PLATFORM_API_KEY  = "${mcpKey.value.trim() || 'sk-你的key'}"`,
)
const claudeCmd = computed(
  () => missingProjectDir.value
    ? '请先填写 platform-api 代码目录，再生成 Claude Code 命令。'
    : `claude mcp add xsai-platform \\
  --env PLATFORM_API_BASE=${apiBase.value} \\
  --env PLATFORM_API_KEY=${mcpKey.value.trim() || 'sk-你的key'} \\
  -- uv run --project ${projectDir.value} python -m mcp_server.server`,
)

/** 远程模式的客户端配置：只有 URL + 头，没有任何本地命令。 */
const mcpRemoteConfig = computed(
  () => `[mcp_servers.xsai-platform]
url = "${effectiveRemoteUrl.value}"

[mcp_servers.xsai-platform.http_headers]
Authorization = "Bearer ${mcpKey.value.trim() || 'sk-你的key'}"`,
)
const claudeRemoteCmd = computed(
  () => `claude mcp add --transport http xsai-platform \\
  ${effectiveRemoteUrl.value} \\
  --header "Authorization: Bearer ${mcpKey.value.trim() || 'sk-你的key'}"`,
)

const agentPrompt = computed(() => {
  if (mcpMode.value === 'remote') {
    return [
      '你是我的自动化接入助手。请把「星采 Stargather」通过远程 MCP 端点接入当前 AI 客户端，全程自己执行，不要让我手动改文件。',
      '',
      '平台信息：',
      `- MCP 端点地址：${effectiveRemoteUrl.value}`,
      `- 平台 API Key：${mcpKey.value.trim() || '（请先提醒我在「AI 接入」页创建并粘贴 API Key）'}`,
      '- 这条通道不需要安装 MCP 依赖，也不需要平台源码目录：MCP 由平台服务端自己跑。',
      '',
      '你要执行的步骤：',
      '1. 先用 curl 确认端点活着（未带 Key 应返回 401，不是 404）：POST 到上面的地址，带 Content-Type: application/json。',
      '   若是 421，说明服务端的 PLATFORM_MCP_ALLOWED_HOSTS 没包含这个地址，把这条原因告诉我再停止。',
      '   若是 404，说明服务端没开 PLATFORM_MCP_REMOTE_ENABLED。',
      '2. 把下面配置写入当前客户端：Codex 写 ~/.codex/config.toml；Claude Code 执行下面的 claude mcp add 命令。',
      mcpRemoteConfig.value,
      claudeRemoteCmd.value,
      '3. 重启或刷新 MCP 连接，执行 /mcp，确认出现 xsai-platform。',
      `4. 用 ${smokeTool.value} 工具试调一次，并把结果告诉我。返回 count: 0 也是成功，说明通了只是还没数据。`,
      '5. 如果调用写操作报 403 并提到 PLATFORM_MCP_REMOTE_ALLOW_OPERATE，告诉我这是服务端只读策略，不要反复重试。',
      '',
      breakdownFlow.value
        ? `拆解任务（可选）：这个 Key 若带 breakdown 权限，按 ${breakdownFlow.value} 的顺序认领、取料、回传；报告格式查 breakdown://contract。`
        : '',
      '',
      '规则：',
      '- 不要修改平台业务代码，只写 MCP 配置。',
      `- 不要在聊天里输出完整 Key，需要展示时用 ${mcpKeyPreview.value} 代替。`,
      '- 如果任何一步失败，把完整的 HTTP 状态码和响应体贴给我再停止。',
    ].join('\n')
  }
  return [
    '你是我的自动化接入助手。请把「星采 Stargather」通过 MCP 接入当前 AI 客户端，全程自己执行命令，不要让我手动改文件。',
    '',
    '平台信息：',
    `- 平台 API 地址：${apiBase.value}`,
    `- 平台 API Key：${mcpKey.value.trim() || '（请先提醒我在「AI 接入」页创建并粘贴 API Key）'}`,
    `- platform-api 项目目录：${projectDir.value || '（请先在页面上填写）'}`,
    '',
    '你要执行的步骤：',
    missingProjectDir.value
      ? '1. 先向我要 platform-api 的部署目录，再执行该目录下的 uv sync --extra mcp。'
      : `1. 进入项目目录并安装 MCP 依赖：cd ${projectDir.value} && uv sync --extra mcp`,
    `2. 运行自检，确认后端连通、Key 有效、可见工具数 = ${manifest.value.tool_count}：PLATFORM_API_BASE=${apiBase.value} PLATFORM_API_KEY=<上面的Key> uv run python -m mcp_server.server --self-check`,
    '3. 自检通过后，把 MCP 配置写入当前客户端：Codex 写 ~/.codex/config.toml；Claude Code 执行下面这条 claude mcp add 命令。',
    mcpConfig.value,
    claudeCmd.value,
    '4. 重启或刷新 MCP 连接，执行 /mcp，确认出现 xsai-platform。',
    `5. 用 ${smokeTool.value} 工具试调一次，并把结果告诉我。`,
    '',
    breakdownFlow.value
      ? `拆解任务（可选）：这个 Key 若带 breakdown 权限，按 ${breakdownFlow.value} 的顺序认领、取料、回传；报告格式查 breakdown://contract，料包自带规则，不要凭记忆编格式。`
      : '',
    '',
    '规则：',
    '- 不要修改平台业务代码，只写 MCP 配置。',
    `- 不要在聊天里输出完整 Key，需要展示时用 ${mcpKeyPreview.value} 代替。`,
    '- 如果任何一步失败，先运行自检命令，把完整报错贴给我再停止。',
  ].join('\n')
})

function fmt(v: string | null) {
  return formatDateTime(v)
}

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    keys.value = await apiCall('list_keys_api_ai_keys_get', {}, { silent: true })
  } catch (e) {
    if (!silent) ElMessage.error(apiErrorMessage(e, '加载 API Key 失败'))
  } finally {
    if (!silent) loading.value = false
  }
}

/** 调用日志的筛选与展开状态。筛选/Key/分页全部下推后端，总数取后端 X-Total-Count。 */
const logStatus = ref('')
const logKey = ref('')
const expandedLogs = reactive(new Set<number>())
const logApprox = ref(false)
const logKeyHints = reactive<Record<string, string>>({})

const {
  items: logItems,
  total: logTotal,
  page: logPage,
  pageSize: logPageSize,
  loading: loadingLogs,
  load: loadLogsPage,
  setPage: setLogPage,
  setFilters: setLogFilters,
} = usePagedList<ApiCallLogOut, { status: string; key_id: string }>(
  async ({ offset, limit, filters, signal }) => {
    const params: {
      limit: number
      offset: number
      status?: 'ok' | 'error' | 'denied'
      key_id?: string
    } = { limit, offset }
    if (filters.status) params.status = filters.status as 'ok' | 'error' | 'denied'
    if (filters.key_id) params.key_id = filters.key_id
    try {
      const { data, total } = await apiCallWithMeta('call_logs_api_ai_call_logs_get', params, {
        signal,
        silent: true,
      })
      logApprox.value = false
      rememberLogKeyLabels(data)
      return { items: data, total }
    } catch (e) {
      // 兼容还没升级到返回 X-Total-Count 的旧后端：退化为“最近 N 条”。
      if (e instanceof Error && e.message.includes('X-Total-Count')) {
        const items = await apiCall('call_logs_api_ai_call_logs_get', params, { signal, silent: true })
        logApprox.value = true
        rememberLogKeyLabels(items)
        return { items, total: items.length }
      }
      throw e
    }
  },
  {
    pageSize: 50,
    initialFilters: { status: '', key_id: '' },
    immediate: false,
    onError: (e) => ElMessage.error(apiErrorMessage(e, '加载调用记录失败')),
  },
)

function rememberLogKeyLabels(items: ApiCallLogOut[]) {
  for (const row of items) {
    if (row.key_id == null) continue
    logKeyHints[String(row.key_id)] = keyLabel(row)
  }
}

function loadLogs(silent = false) {
  return loadLogsPage({ silent })
}

/** Key 下拉选项：当前 Key 列表 + 网页会话 + 日志里出现过的已删除 Key。 */
const logKeyOptions = computed(() => {
  const opts = new Map<string, string>()
  opts.set('web', '管理员网页会话')
  for (const k of keys.value) {
    opts.set(String(k.id), `${k.name}（${k.prefix}…）`)
  }
  for (const [value, label] of Object.entries(logKeyHints)) {
    if (!opts.has(value)) opts.set(value, label)
  }
  if (logKey.value && !opts.has(logKey.value)) {
    opts.set(logKey.value, logKey.value === 'web' ? '管理员网页会话' : `Key #${logKey.value}`)
  }
  return [...opts.entries()].map(([value, label]) => ({ value, label }))
})

const hasLogFilters = computed(() => Boolean(logStatus.value || logKey.value))

function applyLogFilters() {
  expandedLogs.clear()
  void setLogFilters({ status: logStatus.value || '', key_id: logKey.value || '' })
}

function changeLogPage(nextPage: number) {
  expandedLogs.clear()
  void setLogPage(nextPage)
}

function clearLogFilters() {
  logStatus.value = ''
  logKey.value = ''
  expandedLogs.clear()
  void setLogFilters({ status: '', key_id: '' })
}

function toggleLog(id: number) {
  if (expandedLogs.has(id)) expandedLogs.delete(id)
  else expandedLogs.add(id)
}

/** 表格里那行灰字：把原始参数串翻成中文短语（空串表示没参数，不占位）。 */
function paramsText(row: ApiCallLogOut) {
  return humanizeParams(row.params_summary)
}

/** 展开区里把「谁在调」说全：名字 + 编号 + 前缀；Key 被删或网页会话也如实说明。 */
function logCallerDetail(row: ApiCallLogOut) {
  if (row.key_name) {
    const bits = [row.key_prefix ? `前缀 ${row.key_prefix}…` : '', `编号 #${row.key_id}`].filter(Boolean)
    return `${row.key_name}（${bits.join('，')}）`
  }
  if (row.key_id != null) return `已删除的 Key #${row.key_id}（这个 Key 已不在系统里）`
  return '管理员网页会话（没有使用 API Key）'
}

const { run: create, loading: creating } = useAction(async () => {
  if (!form.name.trim()) {
    ElMessage.warning('请填名称')
    return
  }
  if (!form.scopes.length) {
    ElMessage.warning('至少选一个权限')
    return
  }
  try {
    const data = await apiCall('create_key_api_ai_keys_post', {}, { body: form, silent: true })
    dialog.value = false
    newKey.value = data.api_key
    showKey.value = true
    form.name = ''
    await load(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '创建 API Key 失败'))
  }
})

// 一键导入：星采只生成一次性授权码（短 TTL、用一次即废），经 xsai:// 深链交给本机
// 星算助手；桌面端凭码换长期只读密钥并保存到系统钥匙串。长期密钥绝不进 URL。
const { run: pairWithDesktop, loading: pairing } = useAction(async () => {
  if (!secureOrigin.value) {
    ElMessage.warning('请使用 HTTPS 域名，或在本机/局域网私有地址打开页面')
    return
  }
  try {
    const data = await apiCall('create_pair_api_knowledge_pair_post', {}, {
      body: { name: form.name.trim() || '知识库只读连接' },
      silent: true,
    })
    const query = new URLSearchParams({ address: secureOrigin.value, code: data.code })
    pairLink.value = `xsai://kb-import?${query}`
    dialog.value = false
    pairOpen.value = true
    launchPairLink()
    await load(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '生成授权码失败'))
  }
})

function launchPairLink() {
  if (!pairLink.value) return
  const anchor = document.createElement('a')
  anchor.href = pairLink.value
  anchor.rel = 'noopener'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
}

const { copy: copyText, copying } = useClipboard()

function copyKey() {
  return copyText(newKey.value, '已复制')
}

const revokeTarget = ref<any>(null)

// 工具清单不在这里写：它由后端 /api/agent/manifest 给出（目录见 app/core/agent_manifest.py）。
// 页面自己列工具时，加一个工具就会安静地变成过期文档——用户照着界面接了个不存在的名字，
// 而报错看起来像他的配置有问题。
const manifest = ref<AgentManifestOut>({
  contract_version: '',
  tool_count: 0,
  scopes: {},
  tools: [],
  groups: {},
  resources: [],
  settings: {},
  remote: {},
})

const manifestTools = computed(() => manifest.value.tools)

/** 平台当前把拆解交给谁做。读自 manifest.settings，不在前端自己猜。 */
const executorIsExternal = computed(() => manifest.value.settings?.executor === 'external')

/**
 * 视频理解自己的执行方，与拆解分开。读自 manifest.settings.understand：
 * 两者的开关互相独立（用户可能只想外派其中一个），共用一处会显示成一样的。
 */
const understandSettings = computed(
  () => manifest.value.settings?.understand || { executor: 'internal', claim_lease_min: 30, max_attempts: 3 },
)
const understandIsExternal = computed(() => understandSettings.value.executor === 'external')

/** 三种「不做」是不同的状态：关闭 / 外派 / 平台跑。文案必须分开，否则用户分不清该去哪。 */
const understandState = computed(() => {
  const executor = understandSettings.value.executor
  if (executor === 'off') return { label: '关闭', cls: 'warn' }
  if (executor === 'external') return { label: '外部 Agent', cls: 'acc' }
  return { label: '平台自己', cls: 'ok' }
})

/** 权限选项来自后端清单，不在前端写第二份（写死过一次就漂了）。 */
const scopeOptions = computed(() => manifest.value.scopes || {})
const genericScopes = computed(() => Object.fromEntries(Object.entries(scopeOptions.value).filter(([name]) => name !== 'knowledge')))

/** 只在理解还没外派时提示它干嘛用：已经外派了再说一遍就是噪声。 */
const needsUnderstandHint = computed(() => !understandIsExternal.value)

/** 分组与成员都来自 manifest：前端不按路径前缀猜分类，也不自己写分组文案。 */
const toolGroups = computed(() =>
  Object.entries(manifest.value.groups)
    .map(([key, meta]) => ({
      key,
      title: meta.title,
      note: meta.note,
      tools: manifestTools.value.filter((t) => t.group === key),
    }))
    .filter((g) => g.tools.length),
)

/** 自检里的冒烟工具：取第一个只读工具，没有就取第一个。 */
const smokeTool = computed(() => {
  const first = manifestTools.value.find((t) => t.scope === 'read') || manifestTools.value[0]
  return first?.name || '任意查询工具'
})

/** 拆解工序的顺序，从 manifest 的 breakdown 分组里取（清单变了文案跟着变）。 */
const breakdownFlow = computed(() => {
  const names = manifestTools.value.filter((t) => t.group === 'breakdown').map((t) => t.name)
  return names.length ? names.join(' → ') : ''
})

async function loadManifest() {
  try {
    manifest.value = await apiCall('manifest_api_agent_manifest_get', {}, { silent: true })
  } catch {
    // 清单读不到不能让整页瘫掉：Key 管理和接入向导仍然可用，
    // 只是工具区退化成「以 self-check 输出为准」的提示。
    ElMessage.warning('工具清单读取失败，请刷新重试')
    return
  }
  // 端点开着、页面又在 Docker/NAS 上（拿不到源码目录）时，默认给远程模式：
  // 默认停在「本机进程」只会让用户先看到一句「请填写代码目录」的墙。
  if (!modeTouched.value && remoteEnabled.value && !isLocalhostOrigin()) {
    mcpMode.value = 'remote'
  }
}

/** 浏览器就在平台这台机器上 → 大概率有源码，本机进程可用。 */
function isLocalhostOrigin() {
  const h = location.hostname
  return h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '[::1]'
}

function switchLogs() {
  tab.value = 'logs'
  void loadLogs()
}

function confirmRevoke(row: any) {
  revokeTarget.value = row
}

const { run: doRevoke, loading: revoking } = useAction(async () => {
  const target = revokeTarget.value
  if (!target) return
  try {
    await apiCall('revoke_key_api_ai_keys__key_id__delete', { key_id: target.id }, { silent: true })
    revokeTarget.value = null
    ElMessage.success('已吊销')
    await load(true)
  } catch (e) {
    ElMessage.error(apiErrorMessage(e, '吊销 API Key 失败'))
  }
})

async function copyMcp() {
  if (mcpMode.value === 'stdio' && !mcpProjectDir.value.trim()) {
    ElMessage.warning('请先填写 platform-api 代码目录')
    return
  }
  const text = mcpMode.value === 'remote' ? mcpRemoteConfig.value : mcpConfig.value
  await copyText(text, '已复制 MCP 配置')
}

async function copyAgentPrompt() {
  if (!mcpKey.value.trim()) {
    ElMessage.warning('请先填写 API Key（在「API Key」页创建后复制过来）')
    return
  }
  if (mcpMode.value === 'stdio' && !mcpProjectDir.value.trim()) {
    ElMessage.warning('请先填写 platform-api 代码目录')
    return
  }
  if (mcpMode.value === 'remote' && !remoteEnabled.value) {
    // 只警告不拦：用户可能正准备去服务端开开关，提示词本身没问题。
    ElMessage.warning('服务端远程端点未启用，Agent 连上去会拿到 404')
  }
  await copyText(agentPrompt.value, '已复制，粘贴给 Codex / Claude Code 即可')
}

onMounted(() => {
  void load()
  void loadManifest()
})
</script>

<style scoped>
.bar { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.bar .grow { margin-left: auto; }
.export-history { padding: 10px 0; border-bottom: 1px solid var(--line); }
.ui-table-scroll { width: 100%; max-width: 100%; overflow-x: auto; }
@media (max-width: 620px) {
  .bar { row-gap: 8px; }
  .bar .grow { display: none; }
}

/* 调用日志：表格行只放人话，英文标识和原始参数收进展开行 */
.log-filters :deep(.el-select) { max-width: 100%; }
.log-filters .grow { margin-left: auto; }
.log-total { white-space: nowrap; }
.log-lead {
  margin: 0 0 var(--sp-3); color: var(--muted);
  font-size: var(--fs-sm); line-height: 1.65; max-width: 78ch;
}
.ui-table-scroll > .log-table { min-width: 720px; }
.mono { font-family: var(--font-mono); font-size: var(--fs-xs); }
.dim { color: var(--muted); margin-top: 2px; font-size: var(--fs-xs); line-height: 1.5; }
.log-time { white-space: nowrap; }
.who { overflow-wrap: anywhere; }
.detail-row td { background: var(--surface-2); }
.log-detail { display: grid; gap: var(--sp-3); padding: 2px 0 4px; font-size: var(--fs-sm); color: var(--muted); }
.log-summary { margin: 0; color: var(--ink-2); line-height: 1.65; max-width: 78ch; }
.log-note {
  margin: 0; padding: 8px 10px; max-width: 78ch;
  border: 1px solid var(--line-soft); line-height: 1.65; color: var(--ink-2);
}
.log-note.bad {
  border-color: color-mix(in oklab, var(--danger) 32%, var(--line-soft));
  background: var(--danger-soft);
}
.log-note.warn {
  border-color: color-mix(in oklab, var(--warn) 40%, var(--line-soft));
  background: var(--warn-soft);
}
.log-facts {
  display: flex; flex-wrap: wrap; gap: 4px var(--sp-5);
  margin: 0; padding: 0; font-size: var(--fs-sm);
}
.log-facts > div { display: flex; align-items: baseline; gap: 6px; min-width: 0; }
.log-facts dt { color: var(--muted); font-size: var(--fs-xs); flex: none; }
.log-facts dd { margin: 0; color: var(--ink-2); min-width: 0; overflow-wrap: anywhere; }
.log-facts dd.mono { font-size: var(--fs-xs); }
.ui-empty .ui-btn { margin-top: var(--sp-3); }
@media (max-width: 620px) {
  .log-filters .grow { display: none; }
  .log-filters :deep(.el-select) { width: 100% !important; }
  .log-total { width: 100%; }
}

/* MCP 配置代码块 */
.steps { margin: 0 0 4px; padding-left: 20px; color: var(--ink-2); font-size: var(--fs-sm); line-height: 1.9; }
.steps code, .ui-panel-body > .hint code { font-family: var(--font-mono); }
.code {
  margin: 0;
  padding: var(--sp-4);
  background: var(--sidebar-bg);
  color: var(--sidebar-ink);
  border: 1px solid var(--ink);
  font-family: var(--font-mono);
  font-size: var(--fs-sm);
  line-height: 1.6;
  overflow: auto;
  max-height: 420px;
  white-space: pre;
}

/* 工具清单 */
.tool-groups { display: flex; flex-direction: column; gap: var(--sp-5); }
.tool-group + .tool-group { margin-top: var(--sp-5); }
.tool-group-title {
  display: flex; align-items: baseline; gap: 8px;
  margin: 0; font-size: var(--fs-md); font-weight: 800; letter-spacing: 0.01em;
}
.tool-group-count {
  font-family: var(--font-mono); font-size: var(--fs-xs); font-weight: 600;
  color: var(--muted);
}
.tool-group-note { margin: 4px 0 10px; color: var(--muted); font-size: var(--fs-xs); line-height: 1.6; max-width: 72ch; }
.tool-list { display: flex; flex-direction: column; gap: 8px; }
.tool {
  display: grid;
  grid-template-columns: 190px 1fr auto;
  align-items: center;
  gap: 12px;
  padding: 9px 12px;
  border: 1px solid var(--ink);
  background: var(--surface);
  box-shadow: 2px 2px 0 var(--ink);
  font-size: var(--fs-sm);
}
.tool code { font-family: var(--font-mono); color: var(--accent); font-weight: 700; }
.tool span { color: var(--muted); }
.tool-fallback {
  padding: var(--sp-4); border: 1px dashed var(--line-soft); background: var(--surface-2);
  color: var(--muted); font-size: var(--fs-sm); line-height: 1.7;
}
.tool-fallback p { margin: 0; }
.tool-fallback code { font-family: var(--font-mono); color: var(--ink-2); }

/* 执行器状态：一行说清「谁在做、等多久、没人做会怎样」。
   两道工序各一行，行首用固定宽度的标签对齐，两行的徽章才会竖着对得上——
   参差的两行读起来像两个无关的段落，而它们回答的是同一个问题。 */
.executor-line { display: flex; flex-wrap: wrap; align-items: baseline; gap: 10px; margin: 0; color: var(--ink-2); font-size: var(--fs-sm); line-height: 1.75; max-width: 82ch; }
.executor-line + .executor-line { margin-top: 10px; }
.executor-line b { font-family: var(--font-mono); font-weight: 700; }
.executor-label {
  flex: 0 0 auto;
  min-width: 4.5em;
  font-weight: 800;
  letter-spacing: 0.01em;
  color: var(--ink);
}

/* 新手向导：三步概览 + 三项输入 + 可复制提示词 */
.quick-steps { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--sp-3); }
.quick-step {
  display: flex; align-items: flex-start; gap: 10px;
  padding: var(--sp-4); border: 1px solid var(--line-soft); background: var(--surface-2);
}
.quick-step.done {
  border-color: var(--ok);
  background: color-mix(in oklab, var(--ok) 8%, var(--surface));
}
.qs-num {
  flex: none; width: 24px; height: 24px; display: grid; place-items: center;
  background: var(--ink); color: var(--bg); font-weight: 800; font-size: var(--fs-sm);
}
.quick-step.done .qs-num { background: var(--ok); }
.quick-step b { display: block; font-size: var(--fs-sm); }
.quick-step small { display: block; margin-top: 2px; color: var(--muted); font-size: var(--fs-xs); line-height: 1.5; }
.guide-form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--sp-4); }
.gfield { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.gfield > span { font-size: var(--fs-sm); font-weight: 700; }
.gfield small { color: var(--muted); font-size: var(--fs-xs); line-height: 1.55; }
.gfield code { font-family: var(--font-mono); }
/* 端点未启用时的提示：占满整行，不与输入框并排——它不是表单字段。
 * 用 block + 行内徽标而不是 flex：flex 的每个文本段与 <code> 都是独立 flex item，
 * 默认 min-width:auto 不肯收缩，里面的长变量名（PLATFORM_MCP_REMOTE_ENABLED）
 * 会把整页撑到 691px，窄屏直接横向溢出。普通行内流会自然换行。 */
.gfield-note {
  grid-column: 1 / -1; margin: 0;
  padding: var(--sp-3) var(--sp-4);
  background: var(--warn-soft); border: 1px solid color-mix(in oklab, var(--warn) 40%, var(--line));
  font-size: var(--fs-sm); line-height: 1.7; color: var(--ink-2);
  overflow-wrap: anywhere;
}
.gfield-note > .ui-badge { margin-right: var(--sp-2); }
.gfield-note code {
  font-family: var(--font-mono);
  overflow-wrap: anywhere;
}
/* 弹窗里的说明行：不占 label 宽度，直接跟在下拉框下面一行。 */
.form-hint {
  display: block;
  color: var(--muted);
  font-size: var(--fs-xs);
  line-height: 1.6;
}
.form-hint code {
  font-family: var(--font-mono);
  color: var(--ink-2);
}
.prompt-code { max-height: 360px; border-color: var(--accent); }
@media (max-width: 820px) {
  .tool { grid-template-columns: 1fr; gap: 4px; }
  .tool .ui-badge { justify-self: start; }
  .quick-steps, .guide-form { grid-template-columns: 1fr; }
}

/* 确认弹层的外观在 ui.css 统一定义（.ui-modal / .narrow） */
</style>
