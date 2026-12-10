API
===

.. currentmodule:: gcsfs.core

.. autosummary::
   GCSFileSystem
   GCSFileSystem.cat
   GCSFileSystem.du
   GCSFileSystem.exists
   GCSFileSystem.get
   GCSFileSystem.glob
   GCSFileSystem.info
   GCSFileSystem.ls
   GCSFileSystem.mkdir
   GCSFileSystem.mv
   GCSFileSystem.open
   GCSFileSystem.put
   GCSFileSystem.read_block
   GCSFileSystem.rm
   GCSFileSystem.tail
   GCSFileSystem.touch
   GCSFileSystem.get_mapper

.. autosummary::
   GCSFile
   GCSFile.close
   GCSFile.flush
   GCSFile.info
   GCSFile.read
   GCSFile.seek
   GCSFile.tell
   GCSFile.write

.. currentmodule:: gcsfs.mapping

.. currentmodule:: gcsfs.core

.. autoclass:: GCSFileSystem
   :members:
   :inherited-members:

.. autoclass:: GCSFile
   :members:
   :inherited-members:

.. currentmodule:: gcsfs.daily_report

GCS Daily Business-Time Reports
-------------------------------

The :mod:`gcsfs.daily_report` subsystem registers the supplier-declared
``business_time`` (bucketed by the date in its own UTC offset) alongside the
real GCS storage modification time, records reconciliation deliveries as
unique handover receipts, proves notifications with a cache-bypassing
``info`` confirmation, and publishes immutable daily accounts with
revocation and targeted refresh support.

.. automodule:: gcsfs.daily_report
   :members:
   :undoc-members:

.. currentmodule:: gcsfs.mapping

.. raw:: html

    <script data-goatcounter="https://gcsfs.goatcounter.com/count"
        async src="//gc.zgo.at/count.js"></script>
