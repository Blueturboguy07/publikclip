import { useEffect, useId, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'

export interface RowMenuItem {
  id: string
  label: string
  danger?: boolean
  onSelect: () => void
}

/**
 * Compact keyboard-accessible per-row "more" menu (WAI-ARIA Menu Button).
 * Supports Enter/Space/ArrowDown/ArrowUp on trigger, ArrowUp/ArrowDown/Home/End/
 * Enter/Space/Escape/Tab inside the menu, and click-outside dismissal.
 */
export function RowMoreMenu({
  accountLabel,
  items,
  disabled = false
}: {
  accountLabel: string
  items: RowMenuItem[]
  disabled?: boolean
}) {
  const [open, setOpen] = useState(false)
  const [focusIdx, setFocusIdx] = useState(0)
  const menuId = useId()
  const wrapRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([])

  useEffect(() => {
    if (!open) return
    const target = itemRefs.current[focusIdx] ?? itemRefs.current[0]
    target?.focus()
  }, [open, focusIdx])

  useEffect(() => {
    if (!open) return
    const onPointerDown = (e: PointerEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setOpen(false)
      }
    }
    const onWindowKey = (e: globalThis.KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        e.stopPropagation()
        setOpen(false)
        triggerRef.current?.focus()
      }
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onWindowKey)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onWindowKey)
    }
  }, [open])

  if (items.length === 0) {
    return <span className="acc-more-spacer" aria-hidden="true" />
  }

  const openAt = (idx: number) => {
    if (disabled) return
    setFocusIdx(idx)
    setOpen(true)
  }

  const onTriggerKeyDown = (e: KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return
    if (e.key === 'ArrowDown' || e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      if (open) {
        setOpen(false)
      } else {
        openAt(0)
      }
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      openAt(items.length - 1)
    } else if (e.key === 'Escape' && open) {
      e.preventDefault()
      e.stopPropagation()
      setOpen(false)
    }
  }

  const onMenuKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setFocusIdx((i) => (i + 1) % items.length)
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setFocusIdx((i) => (i - 1 + items.length) % items.length)
    } else if (e.key === 'Home') {
      e.preventDefault()
      setFocusIdx(0)
    } else if (e.key === 'End') {
      e.preventDefault()
      setFocusIdx(items.length - 1)
    } else if (e.key === 'Escape') {
      e.preventDefault()
      e.stopPropagation()
      setOpen(false)
      triggerRef.current?.focus()
    } else if (e.key === 'Tab') {
      setOpen(false)
    }
  }

  const choose = (item: RowMenuItem) => {
    setOpen(false)
    triggerRef.current?.focus({ preventScroll: true })
    item.onSelect()
  }

  return (
    <div className="acc-more-wrap" ref={wrapRef}>
      <button
        ref={triggerRef}
        type="button"
        className="dk-btn acc-more-btn"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        aria-label={`More actions for ${accountLabel}`}
        title="More actions"
        disabled={disabled}
        onClick={() => (open ? setOpen(false) : openAt(0))}
        onKeyDown={onTriggerKeyDown}
      >
        <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
          <circle cx="3" cy="8" r="1.4" fill="currentColor" />
          <circle cx="8" cy="8" r="1.4" fill="currentColor" />
          <circle cx="13" cy="8" r="1.4" fill="currentColor" />
        </svg>
      </button>

      {open && (
        <div
          id={menuId}
          role="menu"
          aria-label={`Actions for ${accountLabel}`}
          className="acc-more-menu"
          onKeyDown={onMenuKeyDown}
        >
          {items.map((item, idx) => (
            <button
              key={item.id}
              ref={(el) => {
                itemRefs.current[idx] = el
              }}
              type="button"
              role="menuitem"
              tabIndex={idx === focusIdx ? 0 : -1}
              className={item.danger ? 'acc-more-item danger' : 'acc-more-item'}
              onClick={() => choose(item)}
              onMouseEnter={() => setFocusIdx(idx)}
            >
              {item.label}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
