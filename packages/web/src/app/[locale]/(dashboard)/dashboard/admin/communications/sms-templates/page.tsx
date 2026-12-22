'use client';
import { use } from "react";

import { SmsTemplateList } from '@/modules/communications/components/SmsTemplateList'

interface PageProps {
  params: Promise<{ locale: string }>
}

export default function SmsTemplatesPage(props: PageProps) {
  const params = use(props.params);
  return <SmsTemplateList locale={params.locale} />
}
