import { WebhookList } from '@/modules/communications/components'

interface WebhooksPageProps {
  params: Promise<{
    locale: string
  }>
}

export default async function WebhooksPage(props: WebhooksPageProps) {
  const params = await props.params;
  return <WebhookList locale={params.locale} />
}

export const metadata = {
  title: 'Webhook Configurations',
  description: 'Manage webhook integrations for external systems',
}
