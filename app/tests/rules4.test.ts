// OS10: where the picture of a YouTube post comes from. Made-up data only; expected values from the rule.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { clipRows } from '../src/desk/clips'
import { references } from '../src/desk/learn'
import { toPost, videoId } from '../src/desk/model'
import type { RawStatus } from '../src/desk/types'
import { fileUrl, suggestion } from './make'

const thumb = (url: string) => toPost({ url }, {}, 0).thumb
const picture = (id: string) => `https://i.ytimg.com/vi/${id}/oardefault.jpg`
const forms = [
  (id: string) => `https://youtube.com/shorts/${id}`, (id: string) => `https://www.youtube.com/shorts/${id}`,
  (id: string) => `https://m.youtube.com/shorts/${id}?feature=share`, (id: string) => `https://www.youtube.com/watch?v=${id}`,
  (id: string) => `https://youtube.com/watch?v=${id}&t=10`, (id: string) => `https://youtu.be/${id}`, (id: string) => `https://youtu.be/${id}?si=abc`
]
const hostile = [
  (id: string) => `http://youtube.com/shorts/${id}`, (id: string) => `http://youtu.be/${id}`,
  (id: string) => `https://youtube.com.evil.example/shorts/${id}`, (id: string) => `https://evil.example/youtube.com/shorts/${id}`,
  (id: string) => `https://notyoutube.com/watch?v=${id}`, (id: string) => `https://youtube.com@evil.example/shorts/${id}`,
  (id: string) => `https://youtu.be.evil.example/${id}`, (id: string) => `https://evilyoutu.be/${id}`,
  (id: string) => `https://evil.example/?u=https://youtu.be/${id}`, (id: string) => `https://music.youtube.evil/watch?v=${id}`,
  (id: string) => `https://www.youtube.com/channel/${id}`, (id: string) => `https://www.youtube.com/playlist?v=${id}`,
  (id: string) => `https://www.youtube.com/embed/x?v=${id}`, (id: string) => `https://www.instagram.com/reel/${id}`,
  (id: string) => `javascript://youtube.com/shorts/${id}`, (id: string) => `//youtube.com/shorts/${id}`
]
const idChar = fc.constantFrom(...'abcXYZ019_-.~!*$')
const id = fc.array(idChar, { maxLength: 14 }).map(c => c.join('')).filter(s => s !== '.' && s !== '..')
const goodId = fc.stringMatching(/^[A-Za-z0-9_-]{11}$/)

describe('OS10', () => {
  it('OS10 a picture only for an id of exactly 11 allowed characters from a YouTube address', () => {
    fc.assert(fc.property(fc.constantFrom(...forms), fc.oneof(id, goodId), (form, i) => {
      expect(thumb(form(i))).toBe(/^[A-Za-z0-9_-]{11}$/.test(i) ? picture(i) : null)
    }), { numRuns: 2000 })
  })
  it('OS10 no picture from another host, another scheme or another kind of page', () => {
    fc.assert(fc.property(fc.constantFrom(...hostile), goodId, (form, i) => {
      expect([thumb(form(i)), videoId(form(i))]).toEqual([null, null])
    }), { numRuns: 1000 })
  })
  it('OS10 the id ends the path: one closing "/" and a query are fine, anything more is no id', () => {
    const fine = fc.constantFrom('', '/', '?si=abc', '/?si=abc', '?feature=share&t=3', '?v=zzzzzzzzzzz')
    const more = fc.constantFrom('/more', '/x.jpg', '//', '/a/', '/more?si=abc', '/../../x', '/zzzzzzzzzzz')
    const base = fc.constantFrom('https://youtube.com/shorts/', 'https://www.youtube.com/shorts/', 'https://youtu.be/')
    fc.assert(fc.property(base, goodId, fine, (b, i, t) => { expect(thumb(b + i + t)).toBe(picture(i)) }))
    fc.assert(fc.property(base, goodId, more, (b, i, t) => { expect(thumb(b + i + t)).toBeNull() }))
  })
  it('OS10 nothing between the host and the form, and nothing after "watch"', () => {
    const i = 'madeupVID01'
    for (const url of [`https://youtube.com/x/shorts/${i}`, `https://youtu.be/x/${i}`, `https://youtube.com/watch/more?v=${i}`,
      `https://youtube.com/watchx?v=${i}`, `https://youtube.com/shortsx/${i}`]) expect(thumb(url)).toBeNull()
    expect(thumb(`https://youtube.com/watch/?v=${i}`)).toBe(picture(i))
  })
  it('OS10 junk for an address is no picture and no crash', () => {
    fc.assert(fc.property(fc.anything(), v => { expect(videoId(v)).toBeNull() }))
    for (const url of ['', 'https://', 'https://[', 'https://youtu.be/', 'https://youtube.com/watch']) expect(thumb(url)).toBeNull()
  })
})

describe('OS10 addresses the bot sends', () => {
  const name = fc.stringMatching(/^[a-z0-9]{1,8}$/)
  const good = name.map(n => `https://i.ytimg.com/vi/${n}/sent.jpg`)
  const foreign = fc.tuple(fc.constantFrom(
    'http://i.ytimg.com/', 'https://i.ytimg.com.evil.example/', 'https://evil.example/i.ytimg.com/', 'https://i.ytimg.com@evil.example/',
    'https://evil.example/?u=https://i.ytimg.com/', 'https://img.youtube.com/', 'https://i1.ytimg.com/', 'https://ytimg.com/',
    'https://xi.ytimg.com/', 'https://pics.example.org/', '//i.ytimg.com/', 'data:image/png,', 'file:///'
  ), name).map(([front, n]) => `${front}${n}.jpg`)
  const onPost = (thumb_url: unknown, url?: string) => toPost({ thumb_url: thumb_url as string, url }, {}, 0).thumb
  const onStored = (thumb_url: unknown) => clipRows({ stored_clips: [{ clip_id: 'k', state: 'ready', thumb_url }] } as RawStatus, null, [], fileUrl)[0].thumb

  it('OS10 a sent picture counts if and only if it is https on exactly i.ytimg.com, on posts and stored clips', () => {
    fc.assert(fc.property(good, url => { expect([onPost(url), onStored(url)]).toEqual([url, url]) }))
    fc.assert(fc.property(foreign, url => { expect([onPost(url), onStored(url)]).toEqual([null, null]) }), { numRuns: 500 })
    fc.assert(fc.property(fc.anything(), v => { expect([onPost(v), onStored(v)]).toEqual([null, null]) }))
  })
  it('OS10 a refused picture leaves the one from the video address', () => {
    fc.assert(fc.property(foreign, url => {
      expect(onPost(url, 'https://youtu.be/madeupVID01')).toBe(picture('madeupVID01'))
    }))
  })
  it('OS10 Research: any https host, for references and footage, never plain http', () => {
    fc.assert(fc.property(name, fc.constantFrom('pics.example.org', 'cdn.example.net', 'i.ytimg.com'), (n, host) => {
      const sent = `https://${host}/${n}.jpg`
      const refs = references({ research: { references: [{ url: 'https://youtu.be/refrefref01', thumbnail: sent }] } }, [])
      expect(refs[0].thumb).toBe(sent)
      const own = references(null, [suggestion({ thumbnail: sent })])
      expect(own[0].thumb).toBe(sent)
      expect(references(null, [suggestion({ thumbnail: `http://${host}/${n}.jpg` })])[0].thumb).toBeNull()
    }))
  })
})
