package NightShift::FTP::Pair;

# 无端口传输：控制连接与数据连接都由预建的 AF_UNIX socketpair 承载。
# 仅覆盖连接建立相关的三个点，其余 FTP 行为完全沿用 Net::FTP 3.13，
# 因此 MLSD/NLST/RETR 的命令、回复码与数据连接终态处理都是真实的。

use strict;
use warnings;
use Net::FTP ();
use Net::Cmd ();

our @ISA = qw(Net::FTP);

sub new {
    my ($pkg, %args) = @_;
    my $ctrl = delete $args{control_socket};
    my $pool = delete $args{data_pool};

    bless $ctrl, $pkg;

    ${*$ctrl}{net_ftp_host}    = $args{host};
    ${*$ctrl}{net_ftp_type}    = 'A';
    ${*$ctrl}{net_ftp_blksize} = 10240;
    ${*$ctrl}{net_ftp_passive} = 1;
    ${*$ctrl}{nightshift_data_pool} = $pool;

    $ctrl->autoflush(1);
    $ctrl->debug(exists $args{Debug} ? $args{Debug} : undef);

    unless ($ctrl->response() == Net::Cmd::CMD_OK()) {
        $ctrl->close;
        $@ = $ctrl->message || $@;
        return undef;
    }
    return $ctrl;
}

# 仍向替身真实发送 PASV，留下协商记录；回复里的端口不实际使用。
sub pasv {
    my $ftp = shift;
    delete ${*$ftp}{net_ftp_intern_port};
    if ($ftp->_PASV && $ftp->message =~ m{(\d+,\d+,\d+,\d+),(\d+),(\d+)}) {
        return ${*$ftp}{net_ftp_pasv} = [ '127.0.0.1', 256 * $2 + $3 ];
    }
    return;
}

# 数据连接不是 connect 出来的，而是从预建队列取下一个 socketpair 客户端。
sub _dataconn {
    my $ftp = shift;
    my $pool = ${*$ftp}{nightshift_data_pool};
    my $sock = shift @$pool or die "data socket pool exhausted";

    my $pkg = 'Net::FTP::' . $ftp->type;
    eval "require $pkg" or die "cannot load $pkg: $@";
    bless $sock, $pkg;

    delete ${*$ftp}{net_ftp_dataconn};
    ${*$ftp}{net_ftp_dataconn} = $sock;
    ${*$sock} = '';
    ${*$sock}{net_ftp_cmd} = $ftp;
    ${*$sock}{net_ftp_blksize} = ${*$ftp}{net_ftp_blksize};
    return $sock;
}

1;
