#!/usr/bin/env python3
"""Exercise Omega's patched DASH session code with synthetic IDs and a recording provider.

Run with the patched inputstream.adaptive source directory as the sole argument.
No media, network, license material, or Kodi process is needed.
"""

from pathlib import Path
import subprocess
import sys
import tempfile


def between(text, begin, end):
    start = text.index(begin)
    return text[start:text.index(end, start)]


def test(root):
    session = (root / "Session.cpp").read_text()
    reader = (root / "samplereader/FragmentedSampleReader.h").read_text()
    main = (root / "main.cpp").read_text()
    opening = between(main, "auto reader = ADP::CreateStreamReader", "stream->SetReader(")
    failed = between(opening, "if (!m_session->PrepareReader(psshSetPos, *reader))", "return false;")
    assert failed.index("reader.reset()") < failed.index("m_session->DeleteStreams()")
    assert "!m_cdmSessions[psshSetPos].m_useTrackKid &&" in session
    period = between(session, "bool CSession::InitializePeriod(", "if (!InitializeDRM(isSessionOpened))")
    assert period.index("return session.m_useTrackKid;") < period.index("isPsshChanged = true;")
    assert period.index("DeleteStreams();") < period.index("DisposeSampleDecrypter();")

    code = r"""
#include <cassert>
#include <cstdint>
#include <string>
#include <vector>
using Id = std::vector<uint8_t>;
enum { LOGERROR };
namespace LOG { void LogF(int, const char*) {} }
namespace DRM { constexpr auto KS_CLEARKEY = "ck"; }
namespace adaptive { enum class TreeType { DASH, HLS, SMOOTH_STREAMING }; }
using adaptive::TreeType;
enum class CryptoMode { NONE, AES_CTR, AES_CBC };
struct Config {
  struct { std::vector<int> keys{1}; std::string serverUrl; } license;
  Config& GetDrmConfig(std::string) { return *this; }
};
namespace CSrvBroker { Config properties; Config& GetKodiProps() { return properties; } }
struct Protection {
  CryptoMode m_cryptoMode{};
  std::string m_licenseUrl;
  int media_{};
};
struct Tree {
  TreeType type{TreeType::DASH};
  TreeType GetTreeType() const { return type; }
  Tree* m_currentPeriod{this};
  std::vector<Protection> sets{3};
  auto& GetPSSHSets() { return sets; }
};
struct Handle {
  Id id;
  const char* GetSessionId() { return "test"; }
};
struct Provider {
  unsigned opens{}, closes{};
  CryptoMode last{};
  Handle* CreateSingleSampleDecrypter(const Id&, std::string, const Id& id,
                                      std::string, bool, CryptoMode mode) {
    ++opens;
    last = mode;
    if (id != Id(16, 1) && id != Id(16, 2)) return nullptr;
    return new Handle{id};
  }
  bool HasLicenseKey(Handle* h, const Id& id) { return h && id == h->id; }
  void GetCapabilities(Handle*, const Id&, int media, int& caps) { caps = media; }
  void DestroySingleSampleDecrypter(Handle* h) { if (h) ++closes; delete h; }
};
struct ISampleReader {
  ISampleReader* m_track{this};
  int entries{1};
  int GetSampleDescriptionCount() const { return entries; }
  Id m_defaultKey;
  bool attached{};
  int caps{};
  Handle* handle{};
  void SetDecrypter(Handle* h, int c) { attached = true; handle = h; caps = c; }
""" + between(reader, "  std::vector<uint8_t> GetDefaultKID()", "  virtual void SetDecrypter").replace(
        " override", "") + r"""
};
struct Slot {
  bool m_sharedCencSsd{}, m_useTrackKid{};
  Handle* m_cencSingleSampleDecrypter{};
  const char* m_cdmSessionStr{};
  int m_decrypterCaps{};
};
struct CSession {
  Tree* m_adaptiveTree;
  Provider* m_decrypter;
  std::vector<Slot> m_cdmSessions{3};
  bool PrepareReader(uint16_t, ISampleReader&);
  void DisposeSampleDecrypter();
  bool defer(std::string defaultKidStr = {}, std::string licenseType = "ck") {
    Slot session;
    do {
""" + between(session, "      if (defaultKidStr.empty() && licenseType", "      const std::vector<uint8_t> defaultKid =") + r"""
      return false;
    } while (false);
    return session.m_useTrackKid;
  }
};
""" + between(session, "void CSession::DisposeSampleDecrypter()", "void CSession::DisposeDecrypter()") + between(
        session, "bool CSession::PrepareReader(", "bool CSession::InitializePeriod(") + r"""
int main() {
  Tree tree;
  Provider provider;
  CSession s{&tree, &provider};
  assert(s.defer() && !s.defer("manifest") && !s.defer("", "other"));
  for (auto type : {TreeType::HLS, TreeType::SMOOTH_STREAMING}) {
    tree.type = type;
    assert(!s.defer());
  }
  tree.type = TreeType::DASH;
  auto& license = CSrvBroker::properties.license;
  license.serverUrl = "test";
  assert(!s.defer());
  license.serverUrl.clear();
  license.keys.clear();
  assert(!s.defer());
  license.keys.push_back(1);

  ISampleReader clear, video, audio, invalid;
  assert(s.PrepareReader(0, clear) && clear.attached && !clear.handle);
  assert(!s.PrepareReader(3, invalid));
  s.m_cdmSessions[1].m_useTrackKid = s.m_cdmSessions[2].m_useTrackKid = s.defer();
  for (int length : {0, 15, 17}) {
    invalid.m_defaultKey = Id(length, 1);
    assert(!s.PrepareReader(1, invalid) && !invalid.attached);
  }
  invalid.m_defaultKey = Id(16, 1);
  invalid.entries = 2;
  assert(!s.PrepareReader(1, invalid) && !invalid.attached && !provider.opens);
  invalid.entries = 1;
  invalid.m_defaultKey = Id(16, 3);
  assert(!s.PrepareReader(1, invalid) && !invalid.attached);
  video.m_defaultKey = Id(16, 1);
  audio.m_defaultKey = Id(16, 2);
  tree.sets[1].media_ = 7;
  tree.sets[2].m_cryptoMode = CryptoMode::AES_CBC;
  assert(s.PrepareReader(1, video) && video.caps == 7 && provider.last == CryptoMode::AES_CTR);
  assert(s.PrepareReader(1, video) && provider.opens == 2);
  assert(!s.PrepareReader(1, audio) && !audio.attached);
  assert(s.PrepareReader(2, audio) && provider.last == CryptoMode::AES_CBC);
  assert(video.handle != audio.handle && provider.opens == 3);
  s.DisposeSampleDecrypter();
  assert(provider.closes == 2 && !s.m_cdmSessions[1].m_useTrackKid);
  s.m_cdmSessions[1].m_useTrackKid = s.defer();
  assert(s.PrepareReader(1, audio) && provider.opens == 4);
  s.DisposeSampleDecrypter();
  assert(provider.closes == 3);
}
"""
    with tempfile.TemporaryDirectory() as work:
        binary = Path(work) / "dash"
        subprocess.run(["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-x", "c++",
                        "-", "-o", binary], input=code, text=True, check=True)
        subprocess.run([binary], check=True, timeout=10)


if __name__ == "__main__":
    test(Path(sys.argv[1]) / "src")
    print("DASH track selection, session lifetime and negative controls passed")
