/**
 * Message of a field API error: the backend sends coded, already translated
 * details ({ detail, error_code, message_es/fr/en }) or a plain string.
 */
export function apiErrorDetail(err: unknown, fallback: string): string {
  const data = (err as { response?: { data?: unknown } })?.response?.data as
    | { detail?: unknown }
    | undefined
  const detail = data?.detail
  if (typeof detail === 'string' && detail) return detail
  if (detail && typeof detail === 'object' && 'detail' in detail) {
    const inner = (detail as { detail?: unknown }).detail
    if (typeof inner === 'string' && inner) return inner
  }
  return fallback
}
