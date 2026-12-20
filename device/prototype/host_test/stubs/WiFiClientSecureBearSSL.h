#pragma once
#include "host.h"
// TLS is not simulated; a handshake delay is modelled in PubSubClient::connect().
namespace BearSSL {
struct X509List { explicit X509List(const char *) {} };
struct PrivateKey { explicit PrivateKey(const char *) {} };
struct WiFiClientSecure {
  void setTrustAnchors(X509List *) {}
  void setClientRSACert(X509List *, PrivateKey *) {}
};
}  // namespace BearSSL
