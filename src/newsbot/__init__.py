import warnings

__version__ = "0.1.0"

# trafilatura'nın bağımlılığı urllib3, SOCKS desteği kurulu değilse her çalıştırmada uyarı basar.
warnings.filterwarnings("ignore", message="SOCKS support in urllib3")
