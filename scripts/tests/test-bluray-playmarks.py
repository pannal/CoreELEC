#!/usr/bin/env python3
"""Exercise explicit seeks and menu entry on a shared libbluray access point.

Pass the patched src/libbluray/bluray.c. Use the real navigation structures,
mark and chapter lookup, seek and event selection. Stub CLPI, stream I/O,
registers and event consumers. No BD-J application or disc is required.
"""
import argparse
from pathlib import Path
import subprocess
import tempfile


def function(source, signature):
    start = source.index(signature)
    return source[start:source.index('\n}', start) + 2] + '\n'


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('source', type=Path)
path = parser.parse_args().source.resolve()
bluray = path.read_text()
navigation = (path.parent / 'bdnav/navigation.c').read_text()

fixture = r'''
#include <assert.h>
#include <stdio.h>
#include "bdnav/navigation.h"

typedef struct {
    NAV_TITLE *title;
    uint64_t s_pos, next_mark_pos;
    int next_mark, uo_restriction_level;
    void *graphics_controller;
    struct { const NAV_CLIP *clip; uint64_t clip_pos; } st0;
} BLURAY;

static uint32_t access_time, seek_time, marks[4];
static unsigned count;
enum { BDJ_EVENT_MARK, BDJ_EVENT_SEEK, BDJ_EVENT_UO_MASKED };
enum { BLURAY_PLAYER_SETTING_UO_RESTRICTION_SAFE };
#define _is_uo_masked(bd, index) ((void)(index), 0)
#define BD_DEBUG(...)
#define _queue_event(...)
#define _update_chapter_psr(...)
#define _update_time_psr(...)
#define gc_run(...)
#define _init_textst_timer(...)
#define bd_mutex_lock(...)
#define bd_mutex_unlock(...)
#define _change_angle(...)
#define SPN(p) ((p)/192)
#define _seek_stream(bd,st,cp,p) (((st)->clip=(cp)), (st)->clip_pos=(p)*192)

static void _bdj_event(BLURAY *bd, int event, uint32_t value)
{
    (void)bd;
    if (event == BDJ_EVENT_SEEK) seek_time = value;
    if (event == BDJ_EVENT_MARK) {
        assert(count < 4);
        marks[count++] = value;
    }
}

static uint32_t clpi_access_point(const struct clpi_cl *cl, uint32_t pkt,
                                  int before, int angle, uint32_t *time)
{
    (void)cl; (void)before; (void)angle;
    *time = access_time;
    return pkt;
}
'''
for signature in ('const NAV_CLIP* nav_mark_search(', 'const NAV_CLIP* nav_chapter_search(',
                  'void nav_clip_packet_search('):
    fixture += function(navigation, signature)
for signature in ('static void _find_next_playmark(', 'static void _playmark_reached(',
                  'static uint32_t _update_time_psr_from_stream(', 'static int64_t _seek_internal(',
                  'int64_t bd_seek_mark(', 'int64_t bd_seek_chapter(', 'int64_t bd_seek_playitem('):
    fixture += function(bluray, signature)

fixture += r'''
static void check(BLURAY *bd, int64_t (*seek)(BLURAY *, unsigned), unsigned index,
                  unsigned first, uint32_t expected_seek)
{
    count = 0;
    seek_time = UINT32_MAX;
    assert(seek(bd, index) == 100 * 192);
    assert(seek_time == expected_seek);
    _playmark_reached(bd);
    assert(count == 0);
    bd->s_pos += 192;
    _playmark_reached(bd);
    _playmark_reached(bd);
    assert(count == 2 - first);
    for (unsigned i = 0; i < count; ++i)
        assert(marks[i] == first + i);
    bd->s_pos += 192;
    _playmark_reached(bd);
    assert(count == 3 - first && marks[count - 1] == 2);
}

int main(void)
{
    MPLS_PL pl = {.list_count = 2};
    NAV_CLIP clips[2] = {0};
    NAV_CLIP *clip = &clips[1];
    clip->title_pkt = 100;
    clip->start_pkt = 7;
    clip->title_time = 45056;
    clip->in_time = 90000;
    clip->out_time = 180000;
    clip->cl = (const struct clpi_cl *)&pl;
    NAV_MARK marks[] = {
        {.clip_ref=1, .clip_pkt=7, .title_pkt=100, .title_time=45056},
        {.clip_ref=1, .clip_pkt=7, .title_pkt=100, .title_time=56306},
        {.clip_ref=1, .clip_pkt=8, .title_pkt=101, .title_time=67556}
    };
    NAV_TITLE title = {.pl=&pl, .clip_list={.count=2, .clip=clips},
                       .mark_list={.count=3, .mark=marks},
                       .chap_list={.count=1, .mark=&marks[1]}};
    BLURAY bd = {.title=&title};

    access_time = clip->in_time;
    check(&bd, bd_seek_playitem, 1, 0, 45056);
    check(&bd, bd_seek_mark, 0, 0, 45056);
    check(&bd, bd_seek_mark, 1, 1, 45056);
    check(&bd, bd_seek_chapter, 0, 1, 45056);

    /* No CLPI time. A playitem falls back to its start. The explicit mark
       still has a logical time, while the actual seek notification stays 0. */
    access_time = 0;
    check(&bd, bd_seek_playitem, 1, 0, 0);
    check(&bd, bd_seek_mark, 1, 1, 0);
    puts("PASS: shared-packet menu, mark and chapter seeks, event order and missing CLPI time");
}
'''
with tempfile.TemporaryDirectory(prefix='bluray-playmarks-') as tmp:
    c = Path(tmp) / 'test.c'
    exe = Path(tmp) / 'test'
    c.write_text(fixture)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-fno-pie', '-no-pie',
                    '-fsanitize=address,undefined',
                    '-I', str(path.parent), '-I', str(path.parent.parent),
                    str(c), '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True, cwd=tmp)
