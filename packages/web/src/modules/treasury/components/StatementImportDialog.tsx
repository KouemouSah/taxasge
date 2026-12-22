/**
 * Import of a bank statement file (MT940 / CAMT.053, 5 MB max). The API
 * detects the format, checks balances, maps each statement to a known
 * collection account and auto-matches the unambiguous lines; the result is
 * shown in place (statements, lines, auto-matched, continuity warnings).
 */

'use client';

import { useCallback, useMemo } from 'react';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useLocale, useTranslations } from 'next-intl';
import { AlertTriangle, CheckCircle2, Loader2, Upload } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import { useImportStatement } from '../hooks/useBank';
import type { StatementImportResult } from '../types/bank';
import { MAX_STATEMENT_BYTES, STATEMENT_ACCEPT, statementFileError } from '../utils/bank';
import { formatDate } from '../utils/reversement';

export function ImportResult({ result }: { result: StatementImportResult }) {
  const t = useTranslations('treasury.bankReconciliation');
  const locale = useLocale();
  const broken = result.statements.filter((s) => s.continuity_ok === false);
  return (
    <div className="space-y-2" data-testid="import-result">
      <p className="flex items-start gap-1.5 rounded-md bg-success-subtle p-2 text-xs text-success-subtle-foreground" role="status">
        <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
        {t('import.summary', { statements: result.statements.length, lines: result.lines, matched: result.auto_matched })}
      </p>
      {broken.length > 0 && (
        <p className="flex items-start gap-1.5 rounded-md bg-warning-subtle p-2 text-xs text-warning-subtle-foreground" role="alert">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
          {t('import.continuityBroken', { n: broken.length })}
        </p>
      )}
      <ul className="max-h-48 overflow-auto rounded-md border text-xs">
        {result.statements.map((s) => (
          <li key={s.id} className="flex items-center justify-between gap-2 border-b px-2 py-1.5 last:border-b-0">
            <span className="min-w-0">
              <span className="block truncate font-medium">
                {s.bank_code} · {s.statement_ref}
              </span>
              <span className="block text-[11px] text-muted-foreground">
                {formatDate(s.opening_date, locale)} – {formatDate(s.closing_date, locale)} · {t('import.lines', { n: s.lines })}
              </span>
            </span>
            <span
              className={
                s.continuity_ok === false
                  ? 'whitespace-nowrap text-[11px] text-destructive'
                  : 'whitespace-nowrap text-[11px] text-muted-foreground'
              }
            >
              {t(`import.continuity.${s.continuity_ok === null ? 'first' : s.continuity_ok ? 'ok' : 'broken'}`)}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function StatementImportDialog({ onClose }: { onClose: () => void }) {
  const t = useTranslations('treasury.bankReconciliation');
  const tb = useTranslations('treasury.bank');
  const importer = useImportStatement();
  const fileMessage = useCallback((code: string) => tb(`errors.codes.${code}`), [tb]);
  const schema = useMemo(
    () =>
      z.object({
        file: z.custom<File | null>().superRefine((file, ctx) => {
          const err = statementFileError(file ?? null);
          if (err) ctx.addIssue({ code: z.ZodIssueCode.custom, message: fileMessage(err) });
        }),
      }),
    [fileMessage],
  );
  const form = useForm<{ file: File | null }>({ resolver: zodResolver(schema), defaultValues: { file: null } });
  const result = importer.data;

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{t('import.title')}</DialogTitle>
          <DialogDescription>{t('import.description')}</DialogDescription>
        </DialogHeader>
        {result ? (
          <>
            <ImportResult result={result} />
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                onClick={() => {
                  importer.reset();
                  form.reset({ file: null });
                }}
              >
                {t('import.another')}
              </Button>
              <Button type="button" onClick={onClose}>
                {t('import.close')}
              </Button>
            </DialogFooter>
          </>
        ) : (
          <Form {...form}>
            <form className="space-y-3" onSubmit={form.handleSubmit((v) => importer.mutate(v.file as File))}>
              <FormField
                control={form.control}
                name="file"
                render={({ field: { onChange, onBlur, name, ref } }) => (
                  <FormItem>
                    <FormLabel>{t('import.file')}</FormLabel>
                    <FormDescription>{t('import.fileHint', { max: MAX_STATEMENT_BYTES / (1024 * 1024) })}</FormDescription>
                    <FormControl>
                      <Input
                        type="file"
                        accept={STATEMENT_ACCEPT}
                        name={name}
                        ref={ref}
                        onBlur={onBlur}
                        onChange={(e) => onChange(e.target.files?.[0] ?? null)}
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <DialogFooter>
                <Button type="button" variant="outline" onClick={onClose}>
                  {tb('common.cancel')}
                </Button>
                <Button type="submit" disabled={importer.isPending}>
                  {importer.isPending ? (
                    <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />
                  ) : (
                    <Upload className="mr-1 h-4 w-4" aria-hidden />
                  )}
                  {t('import.submit')}
                </Button>
              </DialogFooter>
            </form>
          </Form>
        )}
      </DialogContent>
    </Dialog>
  );
}
