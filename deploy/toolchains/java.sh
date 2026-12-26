#!/bin/sh
# java stack (SPEC §3a): Temurin JDK 21, Maven and Gradle, every download checked against a
# pinned checksum. Maven's repository and Gradle's caches live on the /cache volume (ENV in
# Dockerfile.goose), so dependencies are fetched once.
set -eu

JDK_VERSION=21.0.13.1_2
JDK_TAG=jdk-21.0.13.1%2B2
JDK_SHA256_ARM64=8c72816a6b308842d5ed1f13e5826b69c567da4784f7238d7e800efa71fe54b1
JDK_SHA256_AMD64=bb8a93f9ae6e7a693b2b721e85dbeff26ae1a77447985a8d7afcdd9c7cf6222e
MAVEN_VERSION=3.9.16
MAVEN_SHA512=831a8591fe20c8243b1dbe7d71e3244f31d1665b0804b2e825e38cbbe5ce0cafb8338851f90780735568773e0a6cd07bbec107cda0b896b008b861075358b6f6
GRADLE_VERSION=9.9.4
GRADLE_SHA256=b2e9488498a2495d12f499d55c9a16fc48b1961ef051d384e13276e333de9f9b

case "$(dpkg --print-architecture)" in
  arm64) jdk_arch=aarch64; jdk_sum=$JDK_SHA256_ARM64 ;;
  amd64) jdk_arch=x64; jdk_sum=$JDK_SHA256_AMD64 ;;
  *) echo "java: unsupported architecture $(dpkg --print-architecture)" >&2; exit 1 ;;
esac

apt-get update
apt-get install -y --no-install-recommends unzip
rm -rf /var/lib/apt/lists/*

tmp=$(mktemp -d)
curl -fsSL -o "$tmp/jdk.tar.gz" \
  "https://github.com/adoptium/temurin21-binaries/releases/download/${JDK_TAG}/OpenJDK21U-jdk_${jdk_arch}_linux_hotspot_${JDK_VERSION}.tar.gz"
echo "${jdk_sum}  $tmp/jdk.tar.gz" | sha256sum -c -
mkdir -p /opt/java/jdk-21
tar -xzf "$tmp/jdk.tar.gz" -C /opt/java/jdk-21 --strip-components=1

curl -fsSL -o "$tmp/maven.tar.gz" \
  "https://archive.apache.org/dist/maven/maven-3/${MAVEN_VERSION}/binaries/apache-maven-${MAVEN_VERSION}-bin.tar.gz"
echo "${MAVEN_SHA512}  $tmp/maven.tar.gz" | sha512sum -c -
mkdir -p /opt/maven
tar -xzf "$tmp/maven.tar.gz" -C /opt/maven --strip-components=1

curl -fsSL -o "$tmp/gradle.zip" \
  "https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip"
echo "${GRADLE_SHA256}  $tmp/gradle.zip" | sha256sum -c -
unzip -q "$tmp/gradle.zip" -d /opt
mv "/opt/gradle-${GRADLE_VERSION}" /opt/gradle

for tool in java javac jar; do ln -sf "/opt/java/jdk-21/bin/$tool" "/usr/local/bin/$tool"; done
ln -sf /opt/maven/bin/mvn /usr/local/bin/mvn
ln -sf /opt/gradle/bin/gradle /usr/local/bin/gradle
rm -rf "$tmp"

java -version
mvn -v | head -1
gradle --version --quiet | sed -n 2p
