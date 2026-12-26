# Sourced by /etc/profile, including on SSH logins. CacheDir owns cleanup.
if [ -r /etc/release ] && grep -q '^Amlogic-ng\.arm-' /etc/release; then
  export JAVA_HOME="/storage/.kodi/addons/tools.jre.zulu"
  if [ ! -r /usr/lib/coreelec/bdj-runtime.sh ]; then
    export LIBBLURAY_CP="${JAVA_HOME}/"
  fi
fi
