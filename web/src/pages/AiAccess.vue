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
        <button class="ui-btn primary" @click="dialog = true">创建 Key</button>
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
              <td class="strong">{{ row.name }}</td>
              <td class="num">{{ row.prefix }}</td>
              <td>
                <span v-for="s in row.scopes" :key="s" class="ui-badge acc" style="margin-right: 4px">{{ s }}</span>
              </td>
              <td class="num">{{ row.rate_limit_per_min }}</td>
              <td>
                <span class="ui-badge" :class="{ ok: row.enabled }">{{ row.enabled ? '启用' : '已吊销' }}</span>
              </td>
              <td style="text-align: right">
                <button class="ui-btn ghost sm danger" :disabled="!row.enabled" @click="confirmRevoke(row)">吊销</button>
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
          <h2>拆解由谁执行</h2>
          <span class="hint">在「设置 → 爆款拆解」可切换</span>
        </div>
        <div class="ui-panel-body">
          <p class="executor-line">
            <span class="ui-badge" :class="executorIsExternal ? 'acc' : 'ok'">
              {{ executorIsExternal ? '外部 Agent' : '平台自己' }}
            </span>
            <span v-if="executorIsExternal">
              素材会排队等 Agent 认领。认领后 <b>{{ manifest.settings.claim_lease_min }} 分钟</b>内没回传就算失联，
              可被接管；连续 <b>{{ manifest.settings.max_attempts }} 次</b>无人回传
              <template v-if="manifest.settings.internal_fallback">后由平台兜底补跑一次。</template>
              <template v-else>后落成一条可见的失败记录（兜底已关闭）。</template>
            </span>
            <span v-else>拆解由平台调用自己的模型完成，外部 Agent 仍可读料包，但无法回传报告覆盖结果。</span>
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
            <button :class="{ on: mcpMode === 'oauth' }" @click="pickMode('oauth')">Gemini / 云端</button>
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
          <!-- Gemini 这类客户端要的是**公网 HTTPS 的 Server URL**，不是表单里的地址，
               所以单独一项，默认值取后端算出的 OAuth 对外地址。 -->
          <label v-else-if="mcpMode === 'oauth'" class="gfield">
            <span>Server URL（填给 Gemini）</span>
            <el-input
              :model-value="effectiveRemoteUrl"
              placeholder="https://mcp.example.com/mcp"
              @update:model-value="(v: string) => (mcpRemoteUrl = v)"
            >
              <template #append>
                <button class="ui-btn sm" @click="mcpRemoteUrl = ''">用当前地址</button>
              </template>
            </el-input>
            <small>
              必须是 <code>https://</code> 开头的公网地址：Gemini 连不上内网和
              <code>localhost</code>。反代只放行 <code>/mcp</code> 与 OAuth 那几条路径。
            </small>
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
          <!-- OAuth 模式不填 Key：令牌由授权服务器签发，背后绑哪把 Key 是**在同意页上选**的。
               在这里再要一个 Key 会让用户以为要贴到 Gemini 表单里，而那个表单没有这格。 -->
          <div v-if="mcpMode === 'oauth'" class="gfield">
            <span>授权方式</span>
            <p class="oauth-facts">
              Gemini 表单里的「OAuth 客户端 ID / 客户端密钥」<b>两格都留空</b>。
              本服务的 <code>/register</code> 会替它动态注册，点连接后浏览器会弹一个授权页，
              用管理员密码登录一次、选一把 API Key、点同意即可。
            </p>
          </div>
          <label v-else class="gfield">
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
          <!-- OAuth 专用的第二种未就绪状态：端点开着但授权服务器没开。
               这两件事是**两个独立开关**，只报「端点未启用」会让用户以为已经配好了。 -->
          <p v-else-if="mcpMode === 'oauth' && !oauthEnabled" class="gfield-note">
            <span class="ui-badge warn">OAuth 未启用</span>
            Gemini 这类客户端<b>只能</b>走 OAuth，它没有填请求头的地方。现在这条路径是关的：
            设 <code>PLATFORM_MCP_OAUTH_ENABLED=true</code> 与
            <code>PLATFORM_MCP_OAUTH_PUBLIC_BASE</code>（本服务的对外地址）后重启服务。
          </p>
          <p v-else-if="mcpMode === 'oauth'" class="gfield-note ok">
            <span class="ui-badge ok">OAuth 已就绪</span>
            issuer <code>{{ oauthIssuer }}</code>，默认授予 <code>{{ oauthScopes }}</code>
            权限。客户端会拿这个 issuer 做精确比对，报 <code>invalid issuer</code>
            就是它与访问用的域名不一致。
          </p>
        </div>
      </section>

      <!-- OAuth 这条路是「在别人的网页里点几下」，没有可复制给 Agent 的配置，
           所以整块提示词面板按模式隐藏——给它生成一份提示词只会是幻觉内容。 -->
      <section v-if="mcpMode !== 'oauth'" class="ui-panel prompt-panel">
        <div class="ui-panel-head">
          <h2>一键接入提示词</h2>
          <span class="hint">复制整段，粘贴给 Codex / Claude Code / Cursor 里的 Agent</span>
          <div class="grow" />
          <button class="ui-btn primary sm" @click="copyAgentPrompt">复制给 Agent</button>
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
          <h2>{{ mcpMode === 'oauth' ? '在 Gemini 里怎么填' : '或者：手动配置' }}</h2>
          <span class="hint">
            {{ mcpMode === 'oauth' ? '照着点，不需要改任何文件' : 'Agent 不方便执行终端命令时，用下面的配置自己贴' }}
          </span>
          <div class="grow" />
          <button v-if="mcpMode !== 'oauth'" class="ui-btn sm" @click="copyMcp">复制 Codex 配置</button>
        </div>
        <div class="ui-panel-body">
          <template v-if="mcpMode === 'oauth'">
            <ol class="steps">
              <li>在 Gemini 里选「设置自定义的关联应用 → Cloud MCP」。</li>
              <li><b>Server URL</b> 填 <code>{{ effectiveRemoteUrl }}</code>。</li>
              <li>高级设置里的「OAuth 客户端 ID」「OAuth 客户端密钥」<b>都留空</b>：本服务支持动态注册，Gemini 会自己去注册。</li>
              <li>点连接 → 浏览器打开授权页 → 用管理员密码登录 → 选一把 API Key → 点「同意并授权」。</li>
            </ol>
            <div v-if="oauthEnabled" class="oauth-verify">
              <p class="hint" style="display:block;margin:14px 0 6px">
                连不上先自己验一下授权服务器（元数据缺了客户端就一直转圈）：
              </p>
              <pre class="code">curl -s {{ oauthIssuer }}/.well-known/oauth-authorization-server | jq '{issuer, authorization_endpoint, token_endpoint, registration_endpoint}'</pre>
              <p class="hint" style="display:block;margin:10px 0 0">
                返回的 <code>issuer</code> 必须等于 <code>{{ oauthIssuer }}</code>，不一致就是
                <code>PLATFORM_MCP_OAUTH_PUBLIC_BASE</code> 配错了。
              </p>
            </div>
            <p class="hint" style="display:block;margin:14px 0 0">
              完整公网部署（域名 / 证书 / 内网穿透 / 反代规则）见
              <code>docs/mcp-public-deployment.md</code>。
            </p>
          </template>
          <template v-else-if="mcpMode === 'remote'">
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
                  <span class="ui-badge" :class="{ acc: t.scope === 'breakdown' }">{{ t.scope }}</span>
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

    <!-- 调用日志 -->
    <template v-else>
      <div class="bar">
        <button class="ui-btn" :disabled="loadingLogs" @click="loadLogs">刷新</button>
        <span class="grow" />
        <span class="ui-badge">共 {{ logs.length }} 条</span>
      </div>
      <section class="ui-panel" v-loading="loadingLogs">
        <div v-if="!loadingLogs && !logs.length" class="ui-empty">
          <div class="big">还没有调用记录</div>
          <p>外部智能体通过 API Key 调用之后，这里会留下审计日志。</p>
        </div>
        <div v-else class="ui-table-scroll">
        <table class="ui-table">
          <thead>
            <tr>
              <th style="width: 180px">时间</th>
              <th style="width: 80px; text-align: right">Key</th>
              <th style="width: 170px">工具</th>
              <th>参数</th>
              <th style="width: 80px">状态</th>
              <th style="width: 100px; text-align: right">耗时(ms)</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, i) in logs" :key="i">
              <td class="num">{{ fmt(row.created_at) }}</td>
              <td class="num">{{ row.key_id }}</td>
              <td class="strong">{{ row.tool }}</td>
              <td class="ellip">{{ row.params_summary || '—' }}</td>
              <td><span class="ui-badge" :class="row.status === 'ok' ? 'ok' : 'bad'">{{ row.status }}</span></td>
              <td class="num">{{ row.duration_ms }}</td>
            </tr>
          </tbody>
        </table>
        </div>
      </section>
    </template>

    <!-- 吊销确认 -->
    <div v-if="revokeTarget" class="ui-modal" @click.self="revokeTarget = null">
      <div class="ui-modal-box">
        <div class="ui-panel-head"><h2>吊销 API Key</h2></div>
        <div class="ui-modal-body">
          <p>确定吊销「{{ revokeTarget.name }}」？吊销后立即失效，使用它的调用会全部失败。</p>
        </div>
        <div class="ui-modal-foot">
          <button class="ui-btn" @click="revokeTarget = null">取消</button>
          <button class="ui-btn danger" @click="doRevoke">确认吊销</button>
        </div>
      </div>
    </div>

    <!-- 创建 Key 弹窗 -->
    <el-dialog v-model="dialog" title="创建 API Key" width="460px">
      <el-form label-width="90px">
        <el-form-item label="名称">
          <el-input v-model="form.name" placeholder="例如：我的智能体" />
        </el-form-item>
        <el-form-item label="权限范围">
          <el-checkbox-group v-model="form.scopes">
            <el-checkbox value="read">read（查询）</el-checkbox>
            <el-checkbox value="operate">operate（建任务/登录）</el-checkbox>
            <el-checkbox value="admin">admin（设置）</el-checkbox>
          </el-checkbox-group>
        </el-form-item>
        <el-form-item label="限流/分">
          <el-input-number v-model="form.rate_limit_per_min" :min="1" :max="6000" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dialog = false">取消</el-button>
        <el-button type="primary" @click="create">创建</el-button>
      </template>
    </el-dialog>

    <!-- 新 Key 明文展示（仅一次） -->
    <el-dialog v-model="showKey" title="请立即保存（只显示这一次）" width="520px">
      <el-alert type="warning" :closable="false" title="关闭后无法再次查看此 Key 明文" style="margin-bottom: 12px" />
      <el-input :model-value="newKey" readonly>
        <template #append>
          <el-button @click="copyKey">复制</el-button>
        </template>
      </el-input>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ElMessage } from 'element-plus/es/components/message/index.mjs'
import { computed, onMounted, reactive, ref } from 'vue'
import { apiCall } from '../api'
import type { KeyCreate, ApiKeyOut, ApiCallLogOut, AgentManifestOut } from '../api.generated'
import { formatDateTime } from '../utils/time'

const tab = ref('keys')
const keys = ref<ApiKeyOut[]>([])
const logs = ref<ApiCallLogOut[]>([])
const loading = ref(false)
const loadingLogs = ref(false)
const dialog = ref(false)
const showKey = ref(false)
const newKey = ref('')
const form = reactive<KeyCreate>({ name: '', scopes: ['read', 'operate'], rate_limit_per_min: 60 })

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
 * 接入方式。三种，对应三类真实客户端，生成的指引差别很大，不能混在一套表单里：
 *
 * - ``stdio``：本机有源码，跑子进程（开发者）。
 * - ``remote``：Docker / NAS 用户，只填 URL + 请求头（Claude Code / Codex）。
 * - ``oauth``：**表单里没有请求头格子**的云端客户端（Gemini Cloud MCP）。
 *   这一类的指引是「OAuth 两格留空 + 点连接」，跟前两种逐字不同——给远程模式
 *   那份 ``Authorization`` 配置，用户在 Gemini 里根本没有地方贴。
 */
const mcpMode = ref<'stdio' | 'remote' | 'oauth'>('stdio')
/** 用户手动切过就不再替他自动选。 */
const modeTouched = ref(false)

function pickMode(mode: 'stdio' | 'remote' | 'oauth') {
  mcpMode.value = mode
  modeTouched.value = true
}

/** 后端是否真的挂载了 /mcp。读自 manifest，不在前端猜。 */
const remoteEnabled = computed(() => manifest.value.remote?.enabled === true)
const remotePath = computed(() => String(manifest.value.remote?.path || '/mcp'))

/**
 * OAuth 授权服务器状态，同样读自 manifest。
 *
 * 为什么不前端拼：``issuer`` 必须与配置**逐字一致**，客户端拿它做精确比对，
 * 拼错一个末尾斜杠就是 ``invalid issuer``。让它由后端算出来、页面照抄，
 * 用户才能把屏幕上那串字面和报错对上。
 */
const oauthEnabled = computed(() => {
  const oauth = manifest.value.remote?.oauth as Record<string, unknown> | undefined
  return oauth?.enabled === true
})
const oauthIssuer = computed(() => {
  const oauth = manifest.value.remote?.oauth as Record<string, unknown> | undefined
  return String(oauth?.issuer || '')
})
const oauthScopes = computed(() => {
  const oauth = manifest.value.remote?.oauth as Record<string, unknown> | undefined
  const list = oauth?.default_scopes
  return Array.isArray(list) && list.length ? list.join('、') : 'read'
})

/** 远程端点地址：主机取自「平台地址」，路径取自后端实际挂载点。 */
const defaultRemoteUrl = computed(() => {
  try {
    return new URL(remotePath.value, apiBase.value).toString()
  } catch {
    return `${apiBase.value}${remotePath.value}`
  }
})

/**
 * OAuth 模式的默认地址取后端算出的 issuer，而不是浏览器当前地址。
 *
 * 理由：管理员常在内网打开这个页面（`http://127.0.0.1:9100`），而 Gemini 要求
 * 公网 `https://`。把内网地址当默认值填给用户，他复制过去只会在 Gemini 里得到
 * 一句「连接失败」——地址本身就不可能通。issuer 是服务端用
 * `PLATFORM_MCP_OAUTH_PUBLIC_BASE` 配出来的对外地址，那才是唯一可能连通的候选。
 */
const defaultOauthUrl = computed(() => {
  const base = oauthIssuer.value
  if (!base) return defaultRemoteUrl.value
  try {
    return new URL(remotePath.value, base).toString()
  } catch {
    return `${base}${remotePath.value}`
  }
})

const mcpRemoteUrl = ref('')

/** 用户没手改过就跟着默认值走，改过就尊重用户。 */
const effectiveRemoteUrl = computed(() => {
  if (mcpRemoteUrl.value.trim()) return mcpRemoteUrl.value.trim()
  return mcpMode.value === 'oauth' ? defaultOauthUrl.value : defaultRemoteUrl.value
})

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

async function load() {
  loading.value = true
  try {
    keys.value = await apiCall('list_keys_api_ai_keys_get')
  } finally {
    loading.value = false
  }
}

async function loadLogs() {
  loadingLogs.value = true
  try {
    logs.value = await apiCall('call_logs_api_ai_call_logs_get')
  } finally {
    loadingLogs.value = false
  }
}

async function create() {
  if (!form.name.trim()) return ElMessage.warning('请填名称')
  if (!form.scopes.length) return ElMessage.warning('至少选一个权限')
  const data = await apiCall('create_key_api_ai_keys_post', {}, { body: form })
  dialog.value = false
  newKey.value = data.api_key
  showKey.value = true
  form.name = ''
  await load()
}

function copyKey() {
  navigator.clipboard?.writeText(newKey.value)
  ElMessage.success('已复制')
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
    manifest.value = await apiCall('manifest_api_agent_manifest_get')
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
  loadLogs()
}

function confirmRevoke(row: any) {
  revokeTarget.value = row
}

async function doRevoke() {
  if (!revokeTarget.value) return
  await apiCall('revoke_key_api_ai_keys__key_id__delete', { key_id: revokeTarget.value.id })
  revokeTarget.value = null
  ElMessage.success('已吊销')
  await load()
}

async function copyMcp() {
  if (mcpMode.value === 'stdio' && !mcpProjectDir.value.trim()) {
    ElMessage.warning('请先填写 platform-api 代码目录')
    return
  }
  try {
    await navigator.clipboard.writeText(
      mcpMode.value === 'remote' ? mcpRemoteConfig.value : mcpConfig.value,
    )
    ElMessage.success('已复制 MCP 配置')
  } catch {
    ElMessage.warning('浏览器不允许自动复制，请手动选择')
  }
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
  try {
    await navigator.clipboard.writeText(agentPrompt.value)
    ElMessage.success('已复制，粘贴给 Codex / Claude Code 即可')
  } catch {
    ElMessage.warning('浏览器不允许自动复制，请手动选择整段提示词')
  }
}

onMounted(() => {
  load()
  loadManifest()
})
</script>

<style scoped>
.bar { display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap; }
.bar .grow { margin-left: auto; }
.ui-table-scroll { width: 100%; max-width: 100%; overflow-x: auto; }
@media (max-width: 620px) {
  .bar { row-gap: 8px; }
  .bar .grow { display: none; }
}
.ellip { max-width: 340px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--muted); }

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

/* 执行器状态：一行说清「谁在做、等多久、没人做会怎样」 */
.executor-line { display: flex; flex-wrap: wrap; align-items: baseline; gap: 10px; margin: 0; color: var(--ink-2); font-size: var(--fs-sm); line-height: 1.75; max-width: 78ch; }
.executor-line b { font-family: var(--font-mono); font-weight: 700; }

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
/* 就绪态的提示：同一套 gfield-note 版式，换成成功色。
 * 与未启用那条**成对出现**，用户能一眼分辨「已配好」和「还没配」。 */
.gfield-note.ok {
  background: var(--ok-soft);
  border-color: color-mix(in oklab, var(--ok) 40%, var(--line));
}
/* OAuth 模式没有输入框只有说明，用普通段落承接；不套卡片（面板里已是卡片）。 */
.oauth-facts {
  margin: 0;
  color: var(--ink-2);
  font-size: var(--fs-sm);
  line-height: 1.75;
  max-width: 72ch;
}
.oauth-facts b { font-weight: 700; }
.oauth-facts code { font-family: var(--font-mono); }
.oauth-verify { margin-top: var(--sp-4); }
.prompt-code { max-height: 360px; border-color: var(--accent); }
@media (max-width: 820px) {
  .tool { grid-template-columns: 1fr; gap: 4px; }
  .tool .ui-badge { justify-self: start; }
  .quick-steps, .guide-form { grid-template-columns: 1fr; }
}

/* 确认弹层的外观在 ui.css 统一定义（.ui-modal / .narrow） */
</style>
