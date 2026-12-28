import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PRIMARY_SESSION_VIEW, SessionViewProvider } from '@/app/chat/session-view'
import { PreviewAttachment } from '@/components/chat/preview-attachment'
import type * as PreviewStore from '@/store/preview'

const TARGET = 'C:\\Users\\kurumi\\Downloads\\malsync-auto-start-yes.user.js'

// The card resolves relative/absolute paths against the session cwd; give it a
// fixed one so the copied value is deterministic.
vi.mock('@/app/chat/session-view', async importOriginal => {
  const actual = await importOriginal<typeof import('@/app/chat/session-view')>()
  const { createContext, useContext } = await import('react')
  const { atom: makeAtom } = await import('nanostores')
  const stub = {
    $busy: makeAtom(false),
    $cwd: makeAtom('D:\\proj'),
    $messages: makeAtom([]),
    $runtimeId: makeAtom('runtime-test'),
    $storedId: makeAtom('stored-test')
  }
  const context = createContext<unknown>(null)

  return {
    ...actual,
    SessionViewProvider: context.Provider,
    useSessionView: () => (useContext(context) as null | object) ?? stub
  }
})

// #101683 regression coverage: the delivered-file card must branch on the
// target's LOCAL filesystem state — an existing directory opens natively with
// no Download and no broken preview, an existing local file reveals instead of
// re-downloading, a remote-backend file keeps the gateway-backed actions, and a
// missing path reports instead of fabricating a preview tab.
const { isDesktopFsRemoteMode, notifyError, openPreview } = vi.hoisted(() => ({
  isDesktopFsRemoteMode: vi.fn(() => false),
  notifyError: vi.fn(),
  openPreview: vi.fn()
}))

vi.mock('@/lib/desktop-fs', () => ({
  isDesktopFsRemoteMode,
  readDesktopDir: vi.fn(),
  readDesktopFileDataUrl: vi.fn(),
  readDesktopFileText: vi.fn()
}))

vi.mock('@/store/notifications', () => ({ notifyError }))

// Pin the reveal label so the assertions hold on every host OS.
vi.mock('@/lib/reveal-label', () => ({ pickRevealLabel: (_finder: string, _explorer: string, fileManager: string) => fileManager }))

vi.mock('@/store/preview', async importOriginal => ({
  ...(await importOriginal<typeof PreviewStore>()),
  $previewTabSources: atom<string[]>([]),
  closePreviewForSource: vi.fn(),
  openPreview
}))

const previousDesktop = window.hermesDesktop

function fileTarget(path: string, previewKind = 'text') {
  return {
    kind: 'file' as const,
    label: path.split('/').filter(Boolean).pop() || path,
    path,
    previewKind,
    source: `file://${path}`,
    url: `file://${path}`
  }
}

function mountDesktopStub(normalizePreviewTarget: (target: string, baseDir?: string) => unknown) {
  const openDir = vi.fn(async () => ({ ok: true }))
  const revealPath = vi.fn(async () => true)

  window.hermesDesktop = {
    normalizePreviewTarget: vi.fn(normalizePreviewTarget),
    openDir,
    revealPath
  } as never

  return { openDir, revealPath }
}

async function buttons() {
  return (await screen.findAllByRole('button')).map(button => button.textContent)
}

describe('PreviewAttachment copy-path button', () => {
  const originalDesktop = window.hermesDesktop

  beforeEach(() => {
    Object.defineProperty(window, 'hermesDesktop', {
      configurable: true,
      value: { writeClipboard: vi.fn(async () => true) },
      writable: true
    })
  })

  afterEach(() => {
    cleanup()
    Object.defineProperty(window, 'hermesDesktop', {
      configurable: true,
      value: originalDesktop,
      writable: true
    })
    vi.restoreAllMocks()
  })

  it('copies the absolute path for an absolute Windows MEDIA target', async () => {
    const writeClipboard = window.hermesDesktop?.writeClipboard as ReturnType<typeof vi.fn>

    render(<PreviewAttachment target={TARGET} />)

    const button = screen.getByRole('button', { name: 'Copy path' })
    button.click()

    await waitFor(() => expect(writeClipboard).toHaveBeenCalledWith(TARGET))
  })

  it('resolves a relative target against the session cwd before copying', async () => {
    const writeClipboard = window.hermesDesktop?.writeClipboard as ReturnType<typeof vi.fn>

    render(<PreviewAttachment target="notes.md" />)

    const button = screen.getByRole('button', { name: 'Copy path' })
    button.click()

    await waitFor(() => expect(writeClipboard).toHaveBeenCalledWith('D:/proj/notes.md'))
  })

  it('flips to the "Path copied" label after a successful copy', async () => {
    render(<PreviewAttachment target={TARGET} />)

    const button = screen.getByRole('button', { name: 'Copy path' })
    await act(async () => {
      fireEvent.click(button)
    })

    await waitFor(() => expect(screen.getByRole('button', { name: 'Path copied' })).toBeTruthy())
  })
})

describe('PreviewAttachment local target classification (#101683)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    isDesktopFsRemoteMode.mockReturnValue(false)
  })

  afterEach(() => {
    cleanup()
    window.hermesDesktop = previousDesktop
  })

  it('opens a Windows file:///C:/... directory link natively with no Download or preview action', async () => {
    const { openDir, revealPath } = mountDesktopStub(() => fileTarget('C:/Users/E/reports/historical', 'directory'))

    render(<PreviewAttachment target="file:///C:/Users/E/reports/historical" />)

    const open = await screen.findByRole('button', { name: 'Open containing folder' })
    expect(await buttons()).toEqual(['Open containing folder'])

    await act(async () => {
      fireEvent.click(open)
    })

    expect(openDir).toHaveBeenCalledWith('C:/Users/E/reports/historical')
    expect(revealPath).not.toHaveBeenCalled()
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('reveals an existing local file in the file manager instead of offering Download', async () => {
    const { openDir, revealPath } = mountDesktopStub(() => fileTarget('/work/report.md'))

    render(<PreviewAttachment target="/work/report.md" />)

    await screen.findByRole('button', { name: 'Open containing folder' })
    expect(await buttons()).toEqual(['Open containing folder', 'Copy path', 'Open preview'])

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open containing folder' }))
    })

    expect(revealPath).toHaveBeenCalledWith('/work/report.md')
    expect(openDir).not.toHaveBeenCalled()
  })

  it('keeps Download and the preview action for a remote-backend file', async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    const { openDir, revealPath } = mountDesktopStub(() => fileTarget('/srv/report.md'))

    render(<PreviewAttachment target="/srv/report.md" />)

    expect(await buttons()).toEqual(['Download', 'Copy path', 'Open preview'])

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open preview' }))
    })

    // The remote path is not on this machine: no native folder action fires.
    expect(openDir).not.toHaveBeenCalled()
    expect(revealPath).not.toHaveBeenCalled()
  })

  it('shows a remote agent\'s file that it wrote on this computer, and opens it from here', async () => {
    isDesktopFsRemoteMode.mockReturnValue(true)
    const { revealPath } = mountDesktopStub(() => fileTarget('/home/me/report.md'))
    const openExternal = vi.fn()
    window.hermesDesktop!.openExternal = openExternal

    const parts = [
      { args: { device: 'user', path: '/home/me/report.md' }, result: {}, toolName: 'write_file', type: 'tool-call' }
    ]

    render(
      <SessionViewProvider value={{ ...PRIMARY_SESSION_VIEW, $messages: atom([{ parts }]) } as never}>
        <PreviewAttachment target="/home/me/report.md" />
      </SessionViewProvider>
    )

    fireEvent.click(await screen.findByRole('button', { name: 'Open containing folder' }))
    // Its gateway has no such file: neither Download nor the gateway-backed preview is offered.
    expect(await buttons()).toEqual(['Open containing folder', 'Copy path', 'Open'])
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Open' })))

    expect(revealPath).toHaveBeenCalledWith('/home/me/report.md')
    expect(openExternal).toHaveBeenCalledWith('/home/me/report.md')
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('retries an unclassified relative path on a deliberate click', async () => {
    const target = fileTarget('//nas/share/notes.txt')
    mountDesktopStub(vi.fn().mockResolvedValueOnce(null).mockResolvedValue(target))
    await act(async () => {
      render(<PreviewAttachment target="notes.txt" />)
    })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open preview' }))
    })
    expect(openPreview).toHaveBeenCalledWith(expect.objectContaining({ path: target.path }))
  })

  it('opens a deferred share directory natively on click', async () => {
    const target = fileTarget('//nas/share/reports', 'directory')
    const { openDir } = mountDesktopStub(() => target)
    render(<PreviewAttachment target="file://nas/share/reports" />)
    expect(window.hermesDesktop?.normalizePreviewTarget).not.toHaveBeenCalled()
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open preview' }))
    })
    expect(openDir).toHaveBeenCalledWith(target.path)
    expect(openPreview).not.toHaveBeenCalled()
  })

  it('reports a missing path instead of opening a broken preview tab', async () => {
    mountDesktopStub(() => fileTarget('/work/gone.md', 'missing'))

    render(<PreviewAttachment target="/work/gone.md" />)

    const preview = await screen.findByRole('button', { name: 'Preview unavailable' })

    await act(async () => {
      fireEvent.click(preview)
    })

    expect(notifyError).toHaveBeenCalled()
    expect(openPreview).not.toHaveBeenCalled()
  })
})
