'use client';

/**
 * Header bell of agents and supervisors (P8-6c).
 *
 * Only the unread count is polled (60 s, paused while the tab is hidden, a
 * partial index serves it); the list loads when the panel opens. Opening a
 * notice marks it read and goes to the escalation list or to the request.
 */
import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { useFormatter, useLocale, useTranslations } from 'next-intl';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { AlertTriangle, Bell, CheckCheck, CheckCircle2, Clock, Loader2, UserCheck } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { cn } from '@/lib/utils';
import { useAgentDashboard } from '@/modules/agent-dashboard/hooks';
import { staffNotificationsApi, type StaffNotification } from './api';
import { notificationHref, notificationMessage } from './notification-view';

export const UNREAD_POLL_MS = 60_000;
const KEY = ['staff-notifications'] as const;

const ICONS = {
  escalation_created: AlertTriangle,
  request_assigned: UserCheck,
  escalation_decided: CheckCircle2,
  escalation_expired: Clock,
} as const;

export function StaffNotificationBell({ className }: { className?: string }) {
  const t = useTranslations('staffNotifications');
  const format = useFormatter();
  const locale = useLocale();
  const router = useRouter();
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  // the agent's workspace, for request links (cached: the sidebar loads it too)
  const { entityCode } = useAgentDashboard();

  const { data: unread = 0 } = useQuery({
    queryKey: [...KEY, 'unread'],
    queryFn: staffNotificationsApi.unreadCount,
    refetchInterval: UNREAD_POLL_MS,
    refetchIntervalInBackground: false,
    staleTime: 30_000,
  });

  const list = useQuery({
    queryKey: [...KEY, 'list'],
    queryFn: () => staffNotificationsApi.list({ limit: 20 }),
    enabled: open,
    staleTime: 0,
  });

  const refresh = () => queryClient.invalidateQueries({ queryKey: KEY });
  const markRead = useMutation({ mutationFn: staffNotificationsApi.markRead, onSettled: refresh });
  const markAll = useMutation({ mutationFn: staffNotificationsApi.markAllRead, onSettled: refresh });

  const openNotice = (n: StaffNotification) => {
    if (!n.read_at) markRead.mutate(n.id);
    const href = notificationHref(n, { locale, entityCode });
    setOpen(false);
    if (href) router.push(href);
  };

  const items = list.data?.items ?? [];
  const badge = unread > 99 ? '99+' : String(unread);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="ghost"
          size="icon"
          className={cn('relative flex-shrink-0', className)}
          aria-label={unread > 0 ? t('bellUnread', { count: unread }) : t('bell')}
        >
          <Bell className="h-5 w-5" />
          {unread > 0 && (
            <span className="absolute -right-0.5 -top-0.5 min-w-[1.1rem] rounded-full bg-destructive px-1 text-[10px] font-semibold leading-[1.1rem] text-destructive-foreground">
              {badge}
            </span>
          )}
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-80 p-0">
        <div className="flex items-center justify-between border-b px-3 py-2">
          <p className="text-sm font-semibold">{t('title')}</p>
          <Button
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-xs"
            disabled={unread === 0 || markAll.isPending}
            onClick={() => markAll.mutate()}
          >
            <CheckCheck className="mr-1 h-3.5 w-3.5" />
            {t('markAllRead')}
          </Button>
        </div>
        <div className="max-h-[60vh] overflow-y-auto">
          {list.isLoading ? (
            <div className="flex justify-center p-6">
              <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('loading')} />
            </div>
          ) : list.isError ? (
            <div className="space-y-2 p-4 text-center text-sm text-muted-foreground">
              <p>{t('loadError')}</p>
              <Button variant="outline" size="sm" onClick={() => list.refetch()}>
                {t('retry')}
              </Button>
            </div>
          ) : items.length === 0 ? (
            <p className="p-6 text-center text-sm text-muted-foreground">{t('empty')}</p>
          ) : (
            <ul role="list">
              {items.map((n) => {
                const Icon = ICONS[n.kind] ?? Bell;
                const msg = notificationMessage(n);
                return (
                  <li key={n.id}>
                    <button
                      type="button"
                      onClick={() => openNotice(n)}
                      className={cn(
                        'flex w-full gap-2 border-b px-3 py-2 text-left text-sm hover:bg-muted/60',
                        !n.read_at && 'bg-primary/5',
                      )}
                    >
                      <Icon className="mt-0.5 h-4 w-4 flex-shrink-0 text-muted-foreground" aria-hidden />
                      <span className="min-w-0 flex-1">
                        <span className={cn('block', !n.read_at && 'font-medium')}>{t(`text.${msg.key}`, msg.values)}</span>
                        <span className="text-xs text-muted-foreground">
                          {format.relativeTime(new Date(n.created_at), new Date())}
                        </span>
                      </span>
                      {!n.read_at && (
                        <span className="mt-1.5 h-2 w-2 flex-shrink-0 rounded-full bg-primary" aria-label={t('unread')} />
                      )}
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </PopoverContent>
    </Popover>
  );
}
