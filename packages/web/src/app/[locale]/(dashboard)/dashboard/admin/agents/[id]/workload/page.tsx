'use client';

/**
 * Agent Workload Detail Page
 * Detailed view of agent workload and configuration
 *
 * @module dashboard/admin/agents/[id]/workload
 * @date 2025-01-14
 */

import { useEffect, useState } from 'react';
import { useRouter, useParams } from 'next/navigation';
import { useLocale, useTranslations } from 'next-intl';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Skeleton } from '@/components/ui/skeleton';
import { Badge } from '@/components/ui/badge';
import { Progress } from '@/components/ui/progress';
import {
  Form,
  FormControl,
  FormDescription,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from '@/components/ui/form';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  ArrowLeft,
  Loader2,
  Briefcase,
  Clock,
  TrendingUp,
  AlertCircle,
  CheckCircle2,
  Calendar,
} from 'lucide-react';
import { useToast } from '@/hooks/use-toast';
import {
  useAgentProfile,
  useAgentWorkload,
  useUpdateAgentWorkload,
} from '@/modules/agents-admin/hooks';
import { WorkloadStats } from '@/modules/agents-admin/components';
import { AgentAvailability } from '@/modules/agents-admin/types';
import { splitList, workloadSchema, workloadToForm, type WorkloadFormData } from './workload-form';
import type { AgentWorkloadUpdateRequest } from '@/modules/agents-admin/types';

// =============================================================================
// COMPONENT
// =============================================================================

export default function AgentWorkloadPage() {
  const router = useRouter();
  const locale = useLocale();
  const params = useParams();
  const { toast } = useToast();
  const tAgents = useTranslations('admin.agents');
  const tCommon = useTranslations('common');
  const [isEditing, setIsEditing] = useState(false);

  const profileId = params.id as string;

  // Queries
  const { data: profile, isLoading: profileLoading } = useAgentProfile(profileId);
  const { data: workload, isLoading: workloadLoading } = useAgentWorkload(profileId, !!profile);

  // Mutation
  const updateMutation = useUpdateAgentWorkload();

  // Form
  const form = useForm<WorkloadFormData>({
    resolver: zodResolver(workloadSchema),
    defaultValues: workloadToForm(workload),
  });

  // The workload arrives after the first render: load it into the form, and
  // drop unsaved edits on cancel (otherwise saving overwrote the agent's real
  // settings with the defaults).
  const { reset } = form;
  useEffect(() => {
    if (workload && !isEditing) reset(workloadToForm(workload));
  }, [workload, isEditing, reset]);

  const watchAvailability = form.watch('availability');

  // Handlers
  const handleSubmit = async (data: WorkloadFormData) => {
    try {
      const updateData: AgentWorkloadUpdateRequest = {
        max_concurrent_assignments: data.max_concurrent_assignments,
        availability: data.availability,
        availability_reason:
          data.availability !== AgentAvailability.AVAILABLE ? data.availability_reason : undefined,
        unavailable_until:
          data.availability !== AgentAvailability.AVAILABLE ? data.unavailable_until : undefined,
        active_specializations: splitList(data.active_specializations),
        preferred_declaration_types: splitList(data.preferred_declaration_types),
      };

      const res = await updateMutation.mutateAsync({
        profileId,
        data: updateData,
      });

      toast({
        title: tAgents('toast.workloadSaved'),
        // an unavailable agent's requests went back to dispatch
        description:
          data.availability !== AgentAvailability.AVAILABLE
            ? tAgents('toast.workReleased', {
                released: res.released_requests,
                kept: res.escalations_kept + res.other_items_kept,
              })
            : undefined,
      });

      setIsEditing(false);
    } catch (error: unknown) {
      const message = error instanceof Error ? error.message : tAgents('workloadPage.updateError');
      toast({
        variant: 'destructive',
        title: tAgents('toast.error'),
        description: message,
      });
    }
  };

  // Loading state
  if (profileLoading || workloadLoading) {
    return (
      <div className="space-y-6">
        <div className="flex items-center gap-4">
          <Skeleton className="h-10 w-10" />
          <Skeleton className="h-8 w-64" />
        </div>
        <Skeleton className="h-[200px] w-full" />
        <Skeleton className="h-[300px] w-full" />
      </div>
    );
  }

  // Error state
  if (!profile) {
    return (
      <div className="space-y-6">
        <div className="flex items-center gap-4">
          <Button variant="ghost" size="icon" onClick={() => router.back()}>
            <ArrowLeft className="h-5 w-5" />
          </Button>
          <h1 className="text-2xl font-bold">{tAgents('detail.notFound')}</h1>
        </div>
        <Card>
          <CardContent className="pt-6">
            <p className="text-muted-foreground">
              {tAgents('workloadPage.notFoundDesc')}
            </p>
            <Button className="mt-4" onClick={() => router.push(`/${locale}/dashboard/admin/agents`)}>
              {tAgents('detail.backToList')}
            </Button>
          </CardContent>
        </Card>
      </div>
    );
  }

  const getAvailabilityBadge = (availability: string) => {
    const variants: Record<string, { variant: 'default' | 'secondary' | 'destructive' | 'outline'; label: string }> = {
      available: { variant: 'default', label: tAgents('availability.available') },
      on_leave: { variant: 'secondary', label: tAgents('availability.onLeave') },
      sick_leave: { variant: 'destructive', label: tAgents('availability.sickLeave') },
      training: { variant: 'outline', label: tAgents('workloadPage.availability.training') },
      mission: { variant: 'outline', label: tAgents('workloadPage.availability.mission') },
      temporarily_unavailable: { variant: 'secondary', label: tAgents('workloadPage.availability.temporarilyUnavailable') },
    };
    const config = variants[availability] || { variant: 'outline', label: availability };
    return <Badge variant={config.variant}>{config.label}</Badge>;
  };

  const getWorkloadStatusColor = (status: string) => {
    const colors: Record<string, string> = {
      available: 'text-green-600',
      normal: 'text-blue-600',
      busy: 'text-yellow-600',
      overloaded: 'text-red-600',
      unavailable: 'text-gray-600',
    };
    return colors[status] || 'text-gray-600';
  };

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-4">
          <Button variant="ghost" size="icon" onClick={() => router.back()}>
            <ArrowLeft className="h-5 w-5" />
          </Button>
          <div>
            <h1 className="text-3xl font-bold tracking-tight flex items-center gap-3">
              <Briefcase className="h-8 w-8" />
              {tAgents('tabs.workload')}
            </h1>
            <p className="text-muted-foreground mt-1">
              {profile.user_full_name} - {profile.ministry_name || profile.entity_name}
            </p>
          </div>
        </div>
      </div>

      {/* Current Status Overview */}
      {workload && (
        <div className="grid gap-4 md:grid-cols-4">
          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm font-medium">{tAgents('table.availability')}</CardTitle>
            </CardHeader>
            <CardContent>
              {getAvailabilityBadge(workload.availability)}
              {workload.availability_reason && (
                <p className="text-xs text-muted-foreground mt-2">{workload.availability_reason}</p>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm font-medium">{tAgents('workloadPage.workloadStatus')}</CardTitle>
            </CardHeader>
            <CardContent>
              <p className={`text-lg font-semibold ${getWorkloadStatusColor(workload.workload_status)}`}>
                {tAgents.has(`status.${workload.workload_status}`)
                  ? tAgents(`status.${workload.workload_status}`)
                  : workload.workload_status}
              </p>
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm font-medium">{tAgents('table.capacity')}</CardTitle>
            </CardHeader>
            <CardContent>
              <div className="space-y-2">
                <p className="text-2xl font-bold">{workload.capacity_percentage}%</p>
                <Progress value={workload.capacity_percentage} className="h-2" />
              </div>
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm font-medium">{tAgents('workloadPage.assignments')}</CardTitle>
            </CardHeader>
            <CardContent>
              <p className="text-2xl font-bold">
                {workload.current_assignments}/{workload.max_concurrent_assignments}
              </p>
              <p className="text-xs text-muted-foreground">{tAgents('workloadPage.activeOverMax')}</p>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Detailed Stats */}
      {workload && <WorkloadStats workload={workload} />}

      {/* Configuration Card */}
      <Card>
        <CardHeader className="flex flex-row items-center justify-between">
          <div>
            <CardTitle>{tAgents('workloadPage.configTitle')}</CardTitle>
            <CardDescription>
              {tAgents('workloadPage.configDesc')}
            </CardDescription>
          </div>
          {!isEditing ? (
            <Button onClick={() => setIsEditing(true)}>
              {tAgents('modify')}
            </Button>
          ) : (
            <Button variant="ghost" onClick={() => setIsEditing(false)}>
              {tCommon('cancel')}
            </Button>
          )}
        </CardHeader>
        <CardContent>
          {!isEditing ? (
            // Read-only view
            <div className="space-y-4">
              <div className="grid gap-4 md:grid-cols-2">
                <div>
                  <p className="text-sm text-muted-foreground">{tAgents('workloadPage.maxConcurrent')}</p>
                  <p className="font-medium">{workload?.max_concurrent_assignments || '-'}</p>
                </div>
                <div>
                  <p className="text-sm text-muted-foreground">{tAgents('table.availability')}</p>
                  <div className="font-medium">{workload?.availability ? getAvailabilityBadge(workload.availability) : tAgents('workloadPage.notDefined')}</div>
                </div>
              </div>

              {workload?.unavailable_until && (
                <div>
                  <p className="text-sm text-muted-foreground">{tAgents('workloadPage.unavailableUntil')}</p>
                  <p className="font-medium">{new Date(workload.unavailable_until).toLocaleDateString()}</p>
                </div>
              )}

              <div>
                <p className="text-sm text-muted-foreground">{tAgents('workloadPage.activeSpecializations')}</p>
                <div className="flex flex-wrap gap-1 mt-1">
                  {workload?.active_specializations?.length ? (
                    workload.active_specializations.map((spec) => (
                      <Badge key={spec} variant="outline" className="text-xs">
                        {spec}
                      </Badge>
                    ))
                  ) : (
                    <span className="text-muted-foreground">{tAgents('workloadPage.noSpecializations')}</span>
                  )}
                </div>
              </div>

              <div>
                <p className="text-sm text-muted-foreground">{tAgents('workloadPage.preferredDeclarationTypes')}</p>
                <div className="flex flex-wrap gap-1 mt-1">
                  {workload?.preferred_declaration_types?.length ? (
                    workload.preferred_declaration_types.map((type) => (
                      <Badge key={type} variant="outline" className="text-xs">
                        {type}
                      </Badge>
                    ))
                  ) : (
                    <span className="text-muted-foreground">{tAgents('workloadPage.noDeclarationTypes')}</span>
                  )}
                </div>
              </div>
            </div>
          ) : (
            // Edit form
            <Form {...form}>
              <form onSubmit={form.handleSubmit(handleSubmit)} className="space-y-6">
                <div className="grid gap-4 md:grid-cols-2">
                  <FormField
                    control={form.control}
                    name="max_concurrent_assignments"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>{tAgents('workloadPage.maxConcurrent')}</FormLabel>
                        <FormControl>
                          <Input type="number" min={1} max={100} {...field} />
                        </FormControl>
                        <FormDescription>
                          {tAgents('workloadPage.maxConcurrentDesc')}
                        </FormDescription>
                        <FormMessage />
                      </FormItem>
                    )}
                  />

                  <FormField
                    control={form.control}
                    name="availability"
                    render={({ field }) => (
                      <FormItem>
                        <FormLabel>{tAgents('table.availability')}</FormLabel>
                        <Select onValueChange={field.onChange} value={field.value}>
                          <FormControl>
                            <SelectTrigger>
                              <SelectValue />
                            </SelectTrigger>
                          </FormControl>
                          <SelectContent>
                            <SelectItem value={AgentAvailability.AVAILABLE}>{tAgents('availability.available')}</SelectItem>
                            <SelectItem value={AgentAvailability.ON_LEAVE}>{tAgents('availability.onLeave')}</SelectItem>
                            <SelectItem value={AgentAvailability.SICK_LEAVE}>{tAgents('availability.sickLeave')}</SelectItem>
                            <SelectItem value={AgentAvailability.TRAINING}>{tAgents('workloadPage.availability.training')}</SelectItem>
                            <SelectItem value={AgentAvailability.MISSION}>{tAgents('workloadPage.availability.mission')}</SelectItem>
                            <SelectItem value={AgentAvailability.TEMPORARILY_UNAVAILABLE}>
                              {tAgents('workloadPage.availability.temporarilyUnavailable')}
                            </SelectItem>
                          </SelectContent>
                        </Select>
                        <FormMessage />
                      </FormItem>
                    )}
                  />
                </div>

                {watchAvailability !== AgentAvailability.AVAILABLE && (
                  <div className="grid gap-4 md:grid-cols-2">
                    <FormField
                      control={form.control}
                      name="availability_reason"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>{tAgents('detail.reason')}</FormLabel>
                          <FormControl>
                            <Input placeholder={tAgents('workloadPage.reasonPlaceholder')} {...field} />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />

                    <FormField
                      control={form.control}
                      name="unavailable_until"
                      render={({ field }) => (
                        <FormItem>
                          <FormLabel>{tAgents('workloadPage.until')}</FormLabel>
                          <FormControl>
                            <Input type="date" {...field} />
                          </FormControl>
                          <FormMessage />
                        </FormItem>
                      )}
                    />
                  </div>
                )}

                <FormField
                  control={form.control}
                  name="active_specializations"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>{tAgents('workloadPage.activeSpecializations')}</FormLabel>
                      <FormControl>
                        <Input placeholder={tAgents('workloadPage.specializationsPlaceholder')} {...field} />
                      </FormControl>
                      <FormDescription>
                        {tAgents('workloadPage.specializationsDesc')}
                      </FormDescription>
                      <FormMessage />
                    </FormItem>
                  )}
                />

                <FormField
                  control={form.control}
                  name="preferred_declaration_types"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>{tAgents('workloadPage.preferredDeclarationTypes')}</FormLabel>
                      <FormControl>
                        <Input placeholder={tAgents('workloadPage.declarationTypesPlaceholder')} {...field} />
                      </FormControl>
                      <FormDescription>
                        {tAgents('workloadPage.declarationTypesDesc')}
                      </FormDescription>
                      <FormMessage />
                    </FormItem>
                  )}
                />

                <div className="flex justify-end gap-3 pt-4">
                  <Button type="button" variant="outline" onClick={() => setIsEditing(false)}>
                    {tCommon('cancel')}
                  </Button>
                  <Button type="submit" disabled={updateMutation.isPending}>
                    {updateMutation.isPending && <Loader2 className="mr-2 h-4 w-4 animate-spin" />}
                    {tCommon('save')}
                  </Button>
                </div>
              </form>
            </Form>
          )}
        </CardContent>
      </Card>

      {/* Activity Timeline */}
      {workload && (
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <Calendar className="h-5 w-5" />
              {tAgents('workloadPage.activityHistory')}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-4">
              <div className="flex items-center gap-3">
                <Clock className="h-5 w-5 text-muted-foreground" />
                <div>
                  <p className="text-sm text-muted-foreground">{tAgents('workloadPage.lastAssignment')}</p>
                  <p className="font-medium">
                    {workload.last_assignment_at
                      ? new Date(workload.last_assignment_at).toLocaleString()
                      : '-'}
                  </p>
                </div>
              </div>

              <div className="flex items-center gap-3">
                <CheckCircle2 className="h-5 w-5 text-green-500" />
                <div>
                  <p className="text-sm text-muted-foreground">{tAgents('workloadPage.lastCompletion')}</p>
                  <p className="font-medium">
                    {workload.last_completion_at
                      ? new Date(workload.last_completion_at).toLocaleString()
                      : '-'}
                  </p>
                </div>
              </div>

              <div className="flex items-center gap-3">
                <AlertCircle className="h-5 w-5 text-orange-500" />
                <div>
                  <p className="text-sm text-muted-foreground">{tAgents('workloadPage.oldestPending')}</p>
                  <p className="font-medium">
                    {workload.oldest_pending_assignment_date
                      ? new Date(workload.oldest_pending_assignment_date).toLocaleDateString()
                      : '-'}
                  </p>
                </div>
              </div>

              <div className="flex items-center gap-3">
                <TrendingUp className="h-5 w-5 text-blue-500" />
                <div>
                  <p className="text-sm text-muted-foreground">{tCommon('updated')}</p>
                  <p className="font-medium">
                    {workload.last_updated_at
                      ? new Date(workload.last_updated_at).toLocaleString()
                      : '-'}
                  </p>
                </div>
              </div>
            </div>
          </CardContent>
        </Card>
      )}
    </div>
  );
}
