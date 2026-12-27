#!/usr/bin/env python3
"""Check BD-J PlayItem component enumeration with JDK 8 and a libbluray-j2se JAR."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

source = r"""
package org.bluray.ti;

import javax.tv.service.navigation.ServiceComponent;
import javax.tv.service.navigation.StreamType;
import org.videolan.StreamInfo;
import org.videolan.TIClip;

public class ComponentTest {
    private static StreamInfo stream(String lang, int subPath) {
        return new StreamInfo((byte)0, (byte)0, (byte)0, ' ', lang, (byte)0, (byte)subPath);
    }

    private static void check(StreamInfo[]... groups) {
        TIClip clip = new TIClip(0, groups[0], groups[1], groups[2], groups[3], groups[4], groups[5]);
        ServiceComponent[] result = new PlayItemImpl(1, 1, clip, null).getComponents();
        StreamType[] types = {StreamType.VIDEO, StreamType.AUDIO, StreamType.SUBTITLES,
                              StreamType.DATA, StreamType.VIDEO, StreamType.AUDIO};
        int count = 0;
        for (StreamInfo[] group : groups)
            count += group.length;
        if (result.length != count)
            throw new AssertionError("Expected " + count + " components, got " + result.length);

        int index = 0;
        for (int group = 0; group < groups.length; group++) {
            for (int j = 0; j < groups[group].length; j++) {
                StreamInfo expected = groups[group][j];
                TitleComponent component = (TitleComponent)result[index++];
                if (component.getStreamType() != types[group] || component.getStreamNumber() != j + 1 ||
                    !expected.getLang().equals(component.getAssociatedLanguage()) ||
                    component.getSubPathId() != expected.getSubPathId())
                    throw new AssertionError("Wrong component in group " + group + " at " + j);
            }
        }
    }

    public static void main(String[] args) {
        StreamInfo[] empty = {};
        StreamInfo[] video = {stream("und", 0)};
        StreamInfo[] audio = {stream("eng", 0), stream("deu", 0)};
        StreamInfo[] pg = {stream("spa", 0)};
        StreamInfo[] ig = {stream("ita", 0)};
        StreamInfo[] secondaryVideo = {stream("und", 1)};
        StreamInfo[] secondaryAudio = {stream("eng", 2)};
        check(video, audio, pg, empty, empty, empty);
        check(video, audio, pg, ig, secondaryVideo, secondaryAudio);
        check(empty, audio, empty, empty, empty, empty);
        check(empty, empty, empty, empty, empty, empty);
    }
}
"""

if __name__ == "__main__":
    jar = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "ComponentTest.java"
        path.write_text(source)
        subprocess.run(["javac", "-cp", jar, "-d", work, path], check=True)
        subprocess.run(["java", "-cp", os.pathsep.join([work, str(jar)]),
                        "org.bluray.ti.ComponentTest"], timeout=20, check=True)
    print("BD-J PlayItem components: PASS")
