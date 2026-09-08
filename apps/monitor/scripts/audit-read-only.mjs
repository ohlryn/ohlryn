import { readdirSync, readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const sourceRoot = fileURLToPath(new URL('../src', import.meta.url))

const files = []
const walk = (directory) => {
  for (const entry of readdirSync(directory, { withFileTypes: true })) {
    const path = `${directory}/${entry.name}`
    if (entry.isDirectory()) walk(path)
    else if (/\.(ts|tsx)$/.test(entry.name) && !/\.test\.(ts|tsx)$/.test(entry.name)) {
      files.push(path)
    }
  }
}
walk(sourceRoot)

const forbidden = [
  {
    label: 'write HTTP method',
    pattern: /method\s*:\s*['"`](POST|PUT|PATCH|DELETE)['"`]/i,
  },
  {
    label: 'credential/private account field',
    pattern: /\b(username|password|accountId|account_id|credential)\s*[?:=]/,
  },
  {
    label: 'monitor auth in durable browser storage',
    pattern: /localStorage\.(setItem|getItem)\([^\n]*(accessToken|auth|token)/i,
  },
  {
    label: 'trading control API or component',
    pattern: /\b(ManualTradingPanel|cancelOrder|cancelAllOrders|closeAllPositions|triggerRebalance|controlBot|controlTrader)\b/,
  },
]

const findings = []
for (const file of files) {
  const text = readFileSync(file, 'utf8')
  for (const rule of forbidden) {
    if (rule.pattern.test(text)) findings.push(`${rule.label}: ${file}`)
  }
}

if (findings.length > 0) {
  console.error(findings.join('\n'))
  process.exit(1)
}

console.log(`read-only audit passed for ${files.length} production TypeScript files`)
