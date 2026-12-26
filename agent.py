import sys
from meter import main
if __name__=='__main__':
    if len(sys.argv)==1:sys.argv.append('watch')
    main()
