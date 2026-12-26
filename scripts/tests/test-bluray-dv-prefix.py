#!/usr/bin/env python3
"""Exercise the libbluray DV recovery window and real M2TS filter on a host."""
import argparse
from pathlib import Path
import subprocess
import tempfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('source', type=Path, help='patched src/libbluray/bluray.c')
args = parser.parse_args()
source = args.source.read_text()
decoders = args.source.resolve().parent / 'decoders'
helpers = source[source.index('static uint16_t _clip_dv_el_pid('):source.index('static int _open_m2ts(')]
preamble = r'''
#include <assert.h>
#include <stdint.h>
#include <string.h>
#include "hdmv_pids.h"
typedef struct { uint16_t pid; unsigned coding_type; } CLPI_PROG_STREAM;
typedef struct { unsigned num_streams; CLPI_PROG_STREAM *streams; } CLPI_PROG;
struct clpi_cl { struct { unsigned num_prog; CLPI_PROG *progs; } program; };
typedef struct { const struct clpi_cl *cl; } NAV_CLIP;
typedef struct { uint64_t clip_pos, clip_block_pos; uint32_t el_prefix; uint16_t el_pid; } BD_STREAM;
#include "m2ts_filter.h"
#include "util/logging.h"
#undef BD_DEBUG
#define BD_DEBUG(...) ((void)0)
#include "m2ts_filter.c"
'''
tests = r'''
static void packet(uint8_t *p, int pid, unsigned pts)
{
    p[4]=0x47; p[5]=0x40|(pid>>8); p[6]=pid; p[7]=0x10;
    p[10]=1; p[11]=0xe0; p[15]=0x80; p[16]=5;
    p[17]=0x21; p[19]=1; p[21]=(pts<<1)|1;
}
int main(void)
{
    CLPI_PROG_STREAM streams[]={{0x1011,0x24},{0x1015,0x24}};
    CLPI_PROG prog={2,streams};
    struct clpi_cl cl={{1,&prog}};
    NAV_CLIP clip={&cl};
    assert(!_clip_dv_el_pid(NULL));
    assert(_clip_dv_el_pid(&clip)==0x1015);
    streams[1].pid=0x1012;
    assert(!_clip_dv_el_pid(&clip));
    streams[1].pid=0x1015;streams[0].coding_type=0x1b;
    assert(!_clip_dv_el_pid(&clip));
    BD_STREAM st={.clip_pos=5001*192};
    _init_el_recover(&st,5001);
    assert(!st.el_prefix && st.clip_block_pos==4992*192);
    st.el_pid=0x1015;
    _init_el_recover(&st,5001);
    assert(st.clip_pos==5001*192 && st.el_prefix==4096*192 && st.clip_block_pos==896*192);
    _skip_clip_bytes(&st,6144);
    assert(st.clip_pos==5001*192 && st.el_prefix==4064*192);
    st.clip_pos=0;_init_el_recover(&st,0);
    assert(!st.el_prefix && !st.clip_block_pos);
    st.clip_pos=5*192;_init_el_recover(&st,5);
    assert(st.el_prefix==5*192 && !st.clip_block_pos);
    uint8_t block[6144]={0};
    packet(block,0x1001,90);
    packet(block+192,0x1011,100);
    packet(block+2*192,0x1100,100);
    packet(block+3*192,0x1015,90);
    packet(block+4*192,0x1015,100);
    packet(block+5*192,0x1011,100);
    packet(block+6*192,0x1015,111);
    st.clip_block_pos=6144;
    _filter_el_prefix(&st,block);
    assert(TS_PID(block)==0x1001 && TS_PID(block+192)==0x1fff && TS_PID(block+2*192)==0x1fff);
    assert(TS_PID(block+3*192)==0x1015 && TS_PID(block+5*192)==0x1011);
    M2TS_FILTER *f=m2ts_filter_init(100,110,1,1,0,0,0x1015);
    assert(f && !m2ts_filter(f,block));
    assert(TS_PID(block+3*192)==0x1fff && TS_PID(block+4*192)==0x1015);
    assert(TS_PID(block+5*192)==0x1011 && TS_PID(block+6*192)==0x1fff);
    m2ts_filter_seek(f,0,100);
    packet(block,0x1015,99);
    assert(!m2ts_filter(f,block) && TS_PID(block)==0x1fff);
    m2ts_filter_close(&f);
}
'''
with tempfile.TemporaryDirectory(prefix='bluray-el-') as tmp:
    path = Path(tmp) / 'test.c'
    path.write_text(preamble + helpers + tests)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-fno-pie', '-no-pie',
                    '-fsanitize=address,undefined', '-I', str(decoders), '-I', str(decoders.parents[1]),
                    str(path), '-o', str(path.with_suffix(''))], check=True)
    subprocess.run([str(path.with_suffix(''))], check=True)
print('PASS DV clip identification, bounded preroll, packet isolation and presentation window')
