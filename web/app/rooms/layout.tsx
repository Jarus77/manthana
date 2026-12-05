import type { Metadata } from 'next'
import type { ReactNode } from 'react'
import './directory.css'

export const metadata: Metadata = {
  title: 'Rooms · Manthana',
  description: 'A room in the team wiki.',
  robots: { index: false, follow: false },
}

export default function Layout({ children }: { children: ReactNode }) {
  return children
}
