import { RoomPage } from '../../RoomPage'

export default async function Page({ params }: { params: Promise<{ org: string; room: string }> }) {
  return <RoomPage {...await params} />
}
