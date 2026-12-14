/**
 * usage-meters — desktop half.
 *
 * Três medidores (Anthropic, OpenAI, Google) na barra de status. Cada um é um anel
 * de progresso com o percentual da janela de 5 h; passar o mouse mostra o
 * tooltip (quanto foi usado e quando redefine) e clicar abre o painel com todas as
 * janelas (5 h, semanal, por modelo), cada uma com sua barra.
 *
 * Os dados vêm do backend Python do próprio pacote (`dashboard/plugin_api.py`,
 * `ctx.rest('/usage')`). Nenhuma credencial passa por aqui.
 *
 * Plain ESM carregado sem compilar: UI com jsx(), sem sintaxe JSX. Só resolvem
 * `@hermes/plugin-sdk`, `react` e `react/jsx-runtime`.
 */
import {
  cn, icons, Popover, PopoverContent, PopoverTrigger, STATUSBAR_AREAS, Tip, useI18n, usePluginI18n, useQuery
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'usage-meters'
/** Início do cluster direito: fica à esquerda dos readouts do chat. */
const ORDER = { anthropic: 1, openai: 2, google: 3 }
/** Altura da barra de status com os anéis duplos (o padrão do app é 1.25rem). */
const BAR_HEIGHT = '1.75rem'
const RING_SIZE = 24
const POLL_MS = 60_000
const POLL_LOADING_MS = 3_000
const WARN_AT = 75
const CRIT_AT = 90

const MONOGRAM = { anthropic: 'A', openai: 'O', google: 'G' }

const EN = {
  title: 'Plan usage limits',
  refresh: 'Refresh',
  fiveHour: '5-hour limit',
  weekly: 'Weekly',
  weeklyModel: model => `Weekly · ${model}`,
  tipUsed: (pct, what) => `${pct}% of the ${what}`,
  tipFiveHour: '5-hour limit',
  tipWeekly: 'weekly limit',
  resetsAt: time => `Resets at ${time}`,
  resetsOn: when => `Resets ${when}`,
  loading: 'Loading usage…',
  unavailable: 'Usage unavailable',
  stale: 'Showing the last known value',
  updated: time => `Updated ${time}`,
  used: pct => `${pct}%`,
  noData: 'No data'
}

const PT = {
  title: 'Limites de uso do plano',
  refresh: 'Atualizar',
  fiveHour: 'Limite de 5 horas',
  weekly: 'Semanal',
  weeklyModel: model => `Semanal · ${model}`,
  tipUsed: (pct, what) => `${pct}% do ${what}`,
  tipFiveHour: 'limite de 5 horas',
  tipWeekly: 'limite semanal',
  resetsAt: time => `Redefine às ${time}`,
  resetsOn: when => `Reinicia ${when}`,
  loading: 'Carregando uso…',
  unavailable: 'Uso indisponível',
  stale: 'Mostrando o último valor conhecido',
  updated: time => `Atualizado às ${time}`,
  used: pct => `${pct}%`,
  noData: 'Sem dados'
}

const ES = {
  title: 'Límites de uso del plan',
  refresh: 'Actualizar',
  fiveHour: 'Límite de 5 horas',
  weekly: 'Semanal',
  weeklyModel: model => `Semanal · ${model}`,
  tipUsed: (pct, what) => `${pct}% del ${what}`,
  tipFiveHour: 'límite de 5 horas',
  tipWeekly: 'límite semanal',
  resetsAt: time => `Se restablece a las ${time}`,
  resetsOn: when => `Se restablece ${when}`,
  loading: 'Cargando uso…',
  unavailable: 'Uso no disponible',
  stale: 'Mostrando el último valor conocido',
  updated: time => `Actualizado a las ${time}`,
  used: pct => `${pct}%`,
  noData: 'Sin datos'
}

// ── helpers puros (exportados para teste) ────────────────────────────────────

/** 'none' | 'ok' | 'warn' | 'crit' conforme o percentual usado. */
export function levelFor(percent) {
  if (percent == null) return 'none'
  if (percent >= CRIT_AT) return 'crit'
  if (percent >= WARN_AT) return 'warn'
  return 'ok'
}

/** Cor de cada provedor no anel de fora (janela de 5 h). */
export const PROVIDER_COLOR = {
  anthropic: '#DF735C',
  google: '#4285F4',
  openai: '#C4C7CC'
}

/** Versão mais escura do anel de dentro (uso semanal). */
export const PROVIDER_COLOR_DARK = {
  anthropic: '#A8503D',
  google: '#2B5DB5',
  openai: '#8C9099'
}

const CRIT_COLOR = 'var(--ui-red, #E5484D)'
const CRIT_COLOR_DARK = 'color-mix(in srgb, var(--ui-red, #E5484D) 68%, black)'

/** Cor do progresso: a do provedor; vermelho a partir de 90% para o alerta não passar batido.
 *  `dark` = anel de dentro (semanal). */
export function colorFor(id, percent, dark = false) {
  if (levelFor(percent) === 'crit') return dark ? CRIT_COLOR_DARK : CRIT_COLOR
  const table = dark ? PROVIDER_COLOR_DARK : PROVIDER_COLOR
  return table[id] ?? 'var(--ui-accent)'
}

export function windowByKey(provider, key) {
  return provider?.windows?.find(w => w.key === key) ?? null
}

export function primaryWindow(provider) {
  return windowByKey(provider, provider?.primary)
}

/** Janela do anel de dentro: a semanal da mesma conta/grupo do anel de fora (mais gasta, se houver várias). */
export function weeklyWindow(provider) {
  const primary = primaryWindow(provider)
  if (!primary || primary.kind !== 'five_hour') return null
  const weekly = (provider.windows ?? []).filter(w => w.kind === 'weekly' && w.scope === 'account' && w.used_percent != null)
  const sameGroup = weekly.filter(w => (w.group ?? null) === (primary.group ?? null))
  const pool = sameGroup.length ? sameGroup : weekly
  return pool.length ? pool.reduce((a, b) => (b.used_percent > a.used_percent ? b : a)) : null
}

export function roundPercent(value) {
  return value == null ? null : Math.round(value)
}

function sameDay(a, b) {
  return a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate()
}

/** `Redefine às 19:40` (hoje) ou `Reinicia 21 de dez., 7:00` (outro dia). '' sem horário. */
export function formatReset(epochSeconds, locale, t, now = new Date()) {
  if (!epochSeconds) return ''
  const when = new Date(epochSeconds * 1000)
  if (Number.isNaN(when.getTime())) return ''
  const time = new Intl.DateTimeFormat(locale, { hour: 'numeric', minute: '2-digit' }).format(when)
  if (sameDay(when, now)) return t('resetsAt', time)
  const day = new Intl.DateTimeFormat(locale, {
    day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit'
  }).format(when)
  return t('resetsOn', day)
}

/** Nome exibido de uma janela: "Limite de 5 horas", "Semanal · Opus", "Gemini · Semanal". */
export function windowLabel(w, t) {
  const base =
    w.kind === 'five_hour' ? t('fiveHour')
    : w.kind === 'weekly' ? t('weekly')
    : w.kind === 'weekly_model' ? t('weeklyModel', w.label)
    : w.label
  return w.group ? `${w.group} · ${base}` : base
}

// ── interface ────────────────────────────────────────────────────────────────

function useUsage(ctx) {
  return useQuery({
    queryKey: [ID, 'usage'],
    queryFn: () => ctx.rest('/usage'),
    refetchInterval: query =>
      query.state.data?.providers?.some(p => p.status === 'loading') ? POLL_LOADING_MS : POLL_MS,
    refetchOnWindowFocus: true,
    retry: false,
    staleTime: 15_000
  })
}

function useLocale() {
  try {
    return useI18n().locale || undefined
  } catch {
    return undefined
  }
}

function Arc({ center, radius, stroke, percent, color }) {
  const circumference = 2 * Math.PI * radius
  const fraction = percent == null ? 0 : Math.min(1, Math.max(0, percent / 100))
  return [
    jsx('circle', {
      key: 'track', cx: center, cy: center, r: radius, fill: 'none', strokeWidth: stroke, stroke: 'var(--ui-stroke-secondary)'
    }),
    jsx('circle', {
      key: 'value', cx: center, cy: center, r: radius, fill: 'none', strokeWidth: stroke, stroke: color, strokeLinecap: 'round',
      strokeDasharray: `${fraction * circumference} ${circumference}`,
      transform: `rotate(-90 ${center} ${center})`,
      style: { transition: 'stroke-dasharray 400ms ease, stroke 200ms ease' }
    })
  ]
}

/** Anel de fora = janela de 5 h; anel de dentro = semanal (mais escuro). */
function Ring({ percent, weeklyPercent, id, size = RING_SIZE }) {
  const stroke = 2
  const center = size / 2
  const outer = (size - stroke) / 2
  const inner = outer - stroke - 2
  return jsxs('svg', {
    width: size, height: size, viewBox: `0 0 ${size} ${size}`, 'aria-hidden': true, className: 'shrink-0',
    children: [
      ...Arc({ center, radius: outer, stroke, percent, color: colorFor(id, percent) }),
      weeklyPercent !== undefined &&
        Arc({ center, radius: inner, stroke, percent: weeklyPercent, color: colorFor(id, weeklyPercent, true) }),
      jsx('text', {
        x: center, y: center, textAnchor: 'middle', dominantBaseline: 'central', fill: 'currentColor',
        style: { fontSize: size * 0.3, fontWeight: 600 }, children: MONOGRAM[id] ?? '?'
      })
    ]
  })
}

function Bar({ percent, id, dark = false }) {
  return jsx('div', {
    className: 'h-1 w-full overflow-hidden rounded-full',
    style: { background: 'var(--ui-stroke-secondary)' },
    role: 'progressbar',
    'aria-valuemin': 0,
    'aria-valuemax': 100,
    'aria-valuenow': percent ?? 0,
    children: jsx('div', {
      className: 'h-full rounded-full',
      style: {
        width: `${percent ?? 0}%`, background: colorFor(id, percent, dark), transition: 'width 400ms ease, background 200ms ease'
      }
    })
  })
}

function WindowRow({ w, id, locale, t }) {
  const percent = roundPercent(w.used_percent)
  const reset = formatReset(w.resets_at, locale, t)
  return jsxs('div', {
    className: 'flex flex-col gap-1',
    children: [
      jsx('div', { className: 'text-xs text-(--ui-text-primary)', children: windowLabel(w, t) }),
      jsxs('div', {
        className: 'flex items-baseline justify-between gap-3 text-[0.6875rem] text-(--ui-text-tertiary)',
        children: [
          jsx('span', { children: reset }),
          jsx('span', { className: 'tabular-nums text-(--ui-text-secondary)', children: percent == null ? '—' : t('used', percent) })
        ]
      }),
      jsx(Bar, { percent: w.used_percent, id, dark: w.kind !== 'five_hour' })
    ]
  })
}

function Panel({ provider, locale, t, onRefresh, refreshing }) {
  const updated = provider.fetched_at
    ? new Intl.DateTimeFormat(locale, { hour: 'numeric', minute: '2-digit' }).format(new Date(provider.fetched_at * 1000))
    : null
  const heading = [provider.label, provider.plan].filter(Boolean).join(' · ')
  return jsxs('div', {
    className: 'flex w-72 flex-col gap-3 p-3',
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between gap-2',
        children: [
          jsxs('div', {
            className: 'min-w-0 truncate text-xs text-(--ui-text-tertiary)',
            children: [`${t('title')} · `, jsx('span', { className: 'text-(--ui-text-secondary)', children: heading })]
          }),
          jsx(Tip, {
            label: t('refresh'),
            children: jsx('button', {
              type: 'button', 'aria-label': t('refresh'), onClick: onRefresh,
              className: 'inline-flex size-5 shrink-0 items-center justify-center rounded text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground',
              children: jsx(icons.RefreshCw, { className: cn('size-3', refreshing && 'animate-spin') })
            })
          })
        ]
      }),
      provider.windows.length === 0
        ? jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: provider.message || t('noData') })
        : provider.windows.map(w => jsx(WindowRow, { w, id: provider.id, locale, t }, w.key)),
      (provider.stale || updated) && jsx('div', {
        className: 'text-[0.625rem] text-(--ui-text-quaternary)',
        children: [provider.stale ? t('stale') : null, updated ? t('updated', updated) : null].filter(Boolean).join(' · ')
      })
    ]
  })
}

function TipBody({ provider, locale, t }) {
  const primary = primaryWindow(provider)
  if (provider.status === 'loading') return jsx('div', { children: `${provider.label} · ${t('loading')}` })
  if (!primary) {
    return jsx('div', { children: `${provider.label} · ${provider.message || t('unavailable')}` })
  }
  const what = primary.kind === 'weekly' ? t('tipWeekly') : t('tipFiveHour')
  const weekly = weeklyWindow(provider)
  const scope = primary.group ? ` (${primary.group})` : ''
  const reset = formatReset(primary.resets_at, locale, t)
  return jsxs('div', {
    className: 'flex flex-col gap-0.5',
    children: [
      jsx('div', { children: `${provider.label} · ${t('tipUsed', roundPercent(primary.used_percent), what)}${scope}` }),
      reset && jsx('div', { className: 'opacity-70', children: reset }),
      weekly && jsx('div', {
        className: 'mt-1',
        children: t('tipUsed', roundPercent(weekly.used_percent), t('tipWeekly'))
      })
    ]
  })
}

function Meter({ ctx, id }) {
  const t = usePluginI18n(ID)
  const locale = useLocale()
  const usage = useUsage(ctx)
  const provider = usage.data?.providers?.find(p => p.id === id)

  // Não logado / sem o CLI: o medidor some em vez de ocupar espaço com um "—".
  if (!provider || provider.status === 'not_configured' || provider.status === 'unavailable') return null

  const primary = primaryWindow(provider)
  const percent = roundPercent(primary?.used_percent)
  const weekly = weeklyWindow(provider)
  const weeklyPercent = weekly ? roundPercent(weekly.used_percent) : undefined

  const refresh = async () => {
    try {
      const fresh = await ctx.rest('/refresh', { method: 'POST' })
      usage.refetch()
      return fresh
    } catch {
      return null
    }
  }

  return jsxs(Popover, {
    children: [
      jsx(Tip, {
        label: jsx(TipBody, { provider, locale, t }),
        children: jsx(PopoverTrigger, {
          asChild: true,
          children: jsxs('button', {
            type: 'button',
            'aria-label': `${provider.label} ${percent == null ? '' : `${percent}%`}`.trim(),
            className: cn(
              'inline-flex h-full items-center gap-1 rounded-none px-1.5 text-[0.6875rem] tabular-nums transition-colors',
              'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground',
              provider.status === 'error' && 'opacity-60'
            ),
            children: [
              jsx(Ring, { percent, weeklyPercent, id }),
              jsx('span', { children: percent == null ? '—' : `${percent}%` })
            ]
          })
        })
      }),
      jsx(PopoverContent, {
        side: 'top', align: 'end', sideOffset: 8, className: 'p-0', 'aria-label': t('title'),
        children: jsx(Panel, { provider, locale, t, onRefresh: refresh, refreshing: usage.isFetching })
      })
    ]
  })
}

export default {
  id: ID,
  name: 'Usage meters',
  description: 'Plan usage limits for Anthropic, OpenAI and Google in the status bar.',
  register(ctx) {
    ctx.i18n.register({ en: EN, pt: PT, 'pt-BR': PT, es: ES })
    // A barra de status do app tem altura fixa (h-5); com dois anéis ela precisa de mais.
    // O estilo some junto com o plugin (onDispose).
    const style = document.createElement('style')
    style.textContent = `footer[data-slot='statusbar'] { height: ${BAR_HEIGHT}; }`
    document.head.append(style)
    ctx.onDispose(() => style.remove())
    for (const id of ['anthropic', 'openai', 'google']) {
      ctx.register({
        id: `meter-${id}`,
        area: STATUSBAR_AREAS.right,
        order: ORDER[id],
        render: () => jsx(Meter, { ctx, id })
      })
    }
  }
}
