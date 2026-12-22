'use client'

/**
 * AgentAbsencesTab — agents' absences of the site (M7).
 *
 * The weekly proposal, the auto-assignment and the availability list skip
 * an agent on the days of an absence. Reasons come from the backend
 * referential (agent_absences CHECK), never from a hardcoded list.
 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import { useForm } from 'react-hook-form'
import { zodResolver } from '@hookform/resolvers/zod'
import * as z from 'zod'
import { useTranslations } from 'next-intl'
import { toast } from 'sonner'
import { Plus, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import {
  Form, FormControl, FormField, FormItem, FormLabel, FormMessage,
} from '@/components/ui/form'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select'
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from '@/components/ui/table'
import { inspectionApi } from '@/modules/inspections/services/api'
import type { AgentAbsence, AgentAvailability } from '@/modules/inspections/types'
import { apiErrorDetail } from '@/modules/inspections/utils/api-error'

const today = () => new Date().toISOString().slice(0, 10)

export function AgentAbsencesTab({ locationFilter }: { locationFilter?: string }) {
  const t = useTranslations('fieldPlanning')
  const [items, setItems] = useState<AgentAbsence[]>([])
  const [reasons, setReasons] = useState<string[]>([])
  const [agents, setAgents] = useState<AgentAvailability[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const schema = useMemo(() => z.object({
    agent_id: z.string().min(1, t('absences.required')),
    date_from: z.string().min(1, t('absences.required')),
    date_to: z.string().min(1, t('absences.required')),
    reason: z.string().min(1, t('absences.required')),
  }).refine((v) => v.date_to >= v.date_from, { path: ['date_to'], message: t('absences.badRange') }), [t])
  type AbsenceForm = z.infer<typeof schema>
  const form = useForm<z.input<typeof schema>, unknown, z.output<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: { agent_id: '', date_from: today(), date_to: today(), reason: '' },
  })

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const [abs, avail] = await Promise.all([
        inspectionApi.listAbsences({ entity_location_id: locationFilter }),
        inspectionApi.getAgentsAvailability(today(), locationFilter),
      ])
      setItems(abs.items)
      setReasons(abs.reasons)
      setAgents(avail)
    } catch (err) {
      setError(apiErrorDetail(err, t('error')))
    } finally {
      setLoading(false)
    }
  }, [locationFilter, t])

  useEffect(() => { load() }, [load])

  const create = async (values: AbsenceForm) => {
    try {
      await inspectionApi.createAbsence(values)
      toast.success(t('absences.created'))
      form.reset({ ...values, agent_id: '' })
      load()
    } catch (err) {
      toast.error(apiErrorDetail(err, t('error')))
    }
  }

  const cancel = async (id: string) => {
    try {
      await inspectionApi.cancelAbsence(id)
      setItems((prev) => prev.filter((a) => a.id !== id))
    } catch (err) {
      toast.error(apiErrorDetail(err, t('error')))
    }
  }

  return (
    <div className="grid h-full gap-3 overflow-hidden md:grid-cols-[320px_1fr]">
      <Card>
        <CardContent className="p-3">
          <Form {...form}>
            <form onSubmit={form.handleSubmit(create)} className="flex flex-col gap-3">
              <h3 className="text-sm font-semibold">{t('absences.new')}</h3>
              <p className="text-xs text-muted-foreground">{t('absences.hint')}</p>
              <FormField control={form.control} name="agent_id" render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('agent')}</FormLabel>
                  <Select value={field.value} onValueChange={field.onChange}>
                    <FormControl><SelectTrigger><SelectValue placeholder={t('absences.pickAgent')} /></SelectTrigger></FormControl>
                    <SelectContent>
                      {agents.map((a) => <SelectItem key={a.agent_id} value={a.agent_id}>{a.agent_name}</SelectItem>)}
                    </SelectContent>
                  </Select>
                  <FormMessage />
                </FormItem>
              )} />
              <div className="grid grid-cols-2 gap-2">
                <FormField control={form.control} name="date_from" render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('absences.from')}</FormLabel>
                    <FormControl><Input type="date" {...field} /></FormControl>
                    <FormMessage />
                  </FormItem>
                )} />
                <FormField control={form.control} name="date_to" render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('absences.to')}</FormLabel>
                    <FormControl><Input type="date" min={form.watch('date_from')} {...field} /></FormControl>
                    <FormMessage />
                  </FormItem>
                )} />
              </div>
              <FormField control={form.control} name="reason" render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('absences.reason')}</FormLabel>
                  <Select value={field.value} onValueChange={field.onChange}>
                    <FormControl><SelectTrigger><SelectValue placeholder={t('absences.pickReason')} /></SelectTrigger></FormControl>
                    <SelectContent>
                      {reasons.map((r) => <SelectItem key={r} value={r}>{t(`absences.reasons.${r}`)}</SelectItem>)}
                    </SelectContent>
                  </Select>
                  <FormMessage />
                </FormItem>
              )} />
              <Button type="submit" disabled={form.formState.isSubmitting}>
                <Plus className="mr-1 h-4 w-4" />{t('absences.add')}
              </Button>
            </form>
          </Form>
        </CardContent>
      </Card>
      <Card className="overflow-auto">
        <CardContent className="p-3">
          {loading ? <Skeleton className="h-40 w-full" /> : error ? (
            <p className="text-sm text-destructive" role="alert">{error}</p>
          ) : items.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t('absences.empty')}</p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>{t('agent')}</TableHead>
                  <TableHead>{t('absences.period')}</TableHead>
                  <TableHead>{t('absences.reason')}</TableHead>
                  <TableHead className="w-12" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((a) => (
                  <TableRow key={a.id}>
                    <TableCell className="text-sm">{a.agent_name}</TableCell>
                    <TableCell className="text-sm">{a.date_from} → {a.date_to}</TableCell>
                    <TableCell className="text-sm">{t(`absences.reasons.${a.reason}`)}</TableCell>
                    <TableCell>
                      <Button variant="ghost" size="icon" className="h-8 w-8" onClick={() => cancel(a.id)}
                        aria-label={t('absences.cancel')}>
                        <Trash2 className="h-4 w-4" />
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
