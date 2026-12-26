/* Exercise FFmpeg's public parser with synthetic, checksummed major units.
 * The substream payload is never decoded. Times are in microseconds. */
#include <assert.h>
#include <stdio.h>
#include <string.h>

#include "libavcodec/avcodec.h"
#include "libavcodec/mlp.h"
#include "libavutil/intreadwrite.h"

enum { SIZE = 48, PAD = AV_INPUT_BUFFER_PADDING_SIZE };
static uint8_t major_unit[SIZE + PAD], minor_unit[SIZE + PAD];

static void make_units(int mlp)
{
    memset(major_unit, 0, sizeof(major_unit));
    major_unit[1] = SIZE / 2;
    AV_WB32(major_unit + 4, mlp ? 0xf8726fbb : 0xf8726fba);
    major_unit[11] = 1;
    major_unit[20] = 0x10; /* one substream */
    AV_WL16(major_unit + 30, ff_mlp_checksum16(major_unit + 4, 26));
    minor_unit[1] = SIZE / 2;
    minor_unit[0] = 0x60; /* XOR of the header nibbles must be 0xf */
}

static int feed(AVCodecParserContext *p, AVCodecContext *c, uint8_t *data,
                int len, int64_t pts, int64_t pos)
{
    int frames = 0;
    for (int tries = 0; len; ++tries) {
        uint8_t *out;
        int size;
        assert(tries < 4);
        int used = av_parser_parse2(p, c, &out, &size, data, len, pts, pts, pos);
        assert(used >= 0 && used <= len);
        if (size) {
            assert(size == SIZE);
            ++frames;
        }
        data += used;
        len -= used;
        pts = AV_NOPTS_VALUE;
        pos = -1;
    }
    return frames;
}

enum mode { NORMAL, MISSING, SPLIT, MLP };
static void run(int skip, enum mode mode)
{
    enum AVCodecID id = mode == MLP ? AV_CODEC_ID_MLP : AV_CODEC_ID_TRUEHD;
    AVCodecContext *c = avcodec_alloc_context3(NULL);
    AVCodecParserContext *p = av_parser_init(id);
    assert(c && p);
    c->codec_type = AVMEDIA_TYPE_AUDIO;
    c->codec_id = id;
    make_units(mode == MLP);
    const int64_t first = 1799798000;
    const int64_t start = first + skip * 2500 / 3;
    const int pos = 1000 + SIZE * skip;
    for (int i = 0; i < skip; ++i)
        assert(!feed(p, c, minor_unit, SIZE, first + i * 2500 / 3, 1000 + SIZE * i));

    if (mode == SPLIT) {
        assert(!feed(p, c, major_unit, 4, start, pos));
        assert(feed(p, c, major_unit + 4, SIZE - 4, AV_NOPTS_VALUE, pos + 4) == 1);
    } else {
        const int64_t pts = mode == MISSING ? AV_NOPTS_VALUE : start;
        assert(feed(p, c, major_unit, SIZE, pts, pos) == 1);
    }
    assert(p->pts == (mode == NORMAL ? start : first));
    assert(p->dts == p->pts);
    if (mode == NORMAL)
        assert(p->pos == pos && p->frame_offset == pos && !p->offset);

    /* A real discontinuity and subsequent major syncs must keep source PTS. */
    for (int i = 1; i <= 512; ++i) {
        const int64_t pts = start + i * 2500 / 3 + (i >= 256 ? 500000 : 0);
        uint8_t *unit = i % 128 ? minor_unit : major_unit;
        assert(feed(p, c, unit, SIZE, pts, pos + i * SIZE) == 1);
        assert(p->pts == pts && p->dts == pts && p->pos == pos + i * SIZE);
    }
    if (mode == NORMAL && skip == 114) {
        /* Losing sync in an established stream keeps the original recovery
         * timestamp even if another packet starts at a major unit. */
        uint8_t bad[SIZE + PAD] = {0};
        bad[1] = SIZE / 2;
        assert(!feed(p, c, bad, SIZE, 5000000, pos + 513 * SIZE));
        assert(!feed(p, c, minor_unit, SIZE, 5001000, pos + 514 * SIZE));
        assert(feed(p, c, major_unit, SIZE, 5002000, pos + 515 * SIZE) == 1);
        assert(p->pts == 5000000);
    }
    av_parser_close(p);
    avcodec_free_context(&c);
}

int main(void)
{
    for (int i = 0; i < 128; ++i)
        run(i, NORMAL);
    run(114, MISSING);
    run(114, SPLIT);
    run(114, MLP);
    puts("PASS: TrueHD acquisition, packet metadata, steady timestamps and recovery controls");
}
