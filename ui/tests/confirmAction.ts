import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { expect } from 'vitest'

/** Presses `name` in the open confirmation and waits for the dialog to close. */
export async function confirmAction(name: string): Promise<void> {
  const dialog = await screen.findByRole('dialog')
  fireEvent.click(within(dialog).getByRole('button', { name }))
  await waitFor(() => expect(dialog).not.toBeInTheDocument())
}
